# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from datetime import datetime, timezone, date, timedelta
from zoneinfo import ZoneInfo

from fullfinity.modules.core.timezones import zone_name

# An open attendance older than this is treated as a forgotten check-out and
# capped here rather than accruing an absurd span. Generous enough for any single
# shift; make it a company setting if a site needs a different cap.
MAX_SHIFT_HOURS = 16

# How far outside the day's expected window a punch still counts as that working day — for
# judging the first arrival and last departure of a day split into several records.
_DAY_SLACK = timedelta(hours=6)


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _affected_span(records):
    """The (earliest, latest) check_in/out across a set of records — bounds the anomaly
    resync so it never sweeps an employee's whole history."""
    times = []
    for r in records:
        for v in (_as_datetime(r.check_in), _as_datetime(r.check_out)):
            if v:
                times.append(v)
    return (min(times), max(times)) if times else None


def _union_span(a, b):
    """The span covering both (lo, hi) spans; either may be None."""
    spans = [s for s in (a, b) if s]
    if not spans:
        return None
    return min(s[0] for s in spans), max(s[1] for s in spans)


def _to_utc(naive_local, tz_name):
    """Reinterpret a naive wall-clock time in `tz_name` and return it as naive UTC, so it
    lines up with the UTC-stored check_in/out. Unknown/blank tz → treat as already-UTC."""
    if not naive_local:
        return naive_local
    try:
        zone = ZoneInfo(zone_name(tz_name))
    except Exception:
        return naive_local
    return naive_local.replace(tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)


def _record_id(value):
    """An employee given as a record (or the one-record list `create` returns) or as an id
    — callers pass both — reduced to the id."""
    return value.id if isinstance(value, (Model, RecordList)) else value


def _local_date(naive_utc, tz_name):
    """The calendar day a naive-UTC instant falls on in `tz_name` — the day whose schedule
    it is measured against. Unknown/blank tz → the UTC date."""
    try:
        zone = ZoneInfo(zone_name(tz_name))
    except Exception:
        return naive_utc.date()
    return naive_utc.replace(tzinfo=timezone.utc).astimezone(zone).date()


def _as_datetime(value):
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    return value


class Attendance(Model):
    """One clocked work period: check in → check out. Worked hours are the span;
    overtime is the worked time beyond what the employee's WorkSchedule expects for
    that day — so hours on a company holiday (expected = 0) count entirely as
    overtime. Only one open (not-yet-checked-out) attendance per employee."""

    _verbose_name = "Attendance"
    # Searched by the employee — typing a name into the Attendance picker finds that
    # person's attendances. The display name adds the check-in, written per reader.
    _name_field = "employee"
    _order_by = ["check_in DESC", "id DESC"]
    employee = ManyToOne(
        "Employee",
        related_name="attendances",
        required=True,
        on_delete="CASCADE",
        description="Employee",
    )
    check_in = Datetime(
        required=True,
        default=lambda self: _now(),
        description="Check In",
    )
    check_out = Datetime(description="Check Out")
    worked_hours = Float(
        default=0.0,
        store=True,
        calculate="compute_worked_hours",
        track=True,
        description="Worked Hours",
    )
    overtime_hours = Float(
        default=0.0,
        store=True,
        calculate="compute_overtime_hours",
        description="Overtime Hours",
    )
    company = ManyToOne(
        "Company",
        related_name="attendances",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        # Follows the employee: an HR record belongs to the employee's company, not to
        # whoever happened to create it.
        calculate="compute_company",
        store=True,
        readonly=False,
        description="Company",
        required=True,
    )

    @Model.calculate("employee")
    async def compute_company(self):
        """The employee's company — see `Employee.assign_document_company`."""
        await get_model("Employee").assign_document_company(self)
    anomaly = Selection(
        choices=["Overlapping", "Reversed", "Late", "Early Leave", "Late & Early Leave"],
        store=True,
        calculate="compute_anomaly",
        track=True,
        description="Anomaly",
        hint="Late / Early Leave = the punch is outside the employee's expected window "
        "for the day (their work schedule, or their rostered shift when Employee "
        "Scheduling is installed), beyond the grace in Setup. Reversed = check-out before "
        "check-in; Overlapping = another attendance covers the same time. Advisory only.",
    )
    punch_source = Selection(
        choices=["Manual", "Terminal"],
        default="Manual",
        description="Source",
        hint="How the attendance was recorded — 'Terminal' means a self-service terminal punch.",
    )
    # Buddy-punch deterrent: the still captured by the terminal camera at the moment of
    # each terminal punch. Not identity-verification — an accountability trail a manager
    # reviews. Only populated for terminal punches with the 'Require photo' setting on.
    check_in_photo = File(
        description="Check-In Photo",
        hint="Webcam photo taken at the terminal when checking in.",
    )
    check_out_photo = File(
        description="Check-Out Photo",
        hint="Webcam photo taken at the terminal when checking out.",
    )
    # --- Terminal punch provenance (set only for 'Terminal' source punches) ---
    terminal_device = ManyToOne(
        "AttendanceTerminalDevice",
        related_name="attendances",
        on_delete="SET NULL",
        description="Terminal Device",
        hint="The paired device this terminal punch came from.",
    )

    async def get_display_name(self):
        """"Alice — 10 Nov 2026, 9:02 AM": the check-in in the reader's own form and zone.

        Computed on read, not stored. It used to be saved once as a UTC `strftime` — every
        reader saw the same ISO stamp, hours off their own clock.
        """
        for record in self:
            await record.fetch_related("employee")
            emp_name = record.employee.name if record.employee else t("Attendance")
            ci = _as_datetime(record.check_in)
            record.display_name = (
                t("{employee} — {check_in}", employee=emp_name, check_in=readable_datetime(ci))
                if ci else emp_name
            )

    @Model.calculate("check_in", "check_out")
    async def compute_worked_hours(self):
        for record in self:
            ci = _as_datetime(record.check_in)
            co = _as_datetime(record.check_out)
            if ci and co and co > ci:
                record.worked_hours = round((co - ci).total_seconds() / 3600.0, 2)
            else:
                record.worked_hours = 0.0

    @Model.calculate("check_in", "check_out", "employee", "company")
    async def compute_overtime_hours(self):
        """Overtime is the time worked beyond the schedule FOR THE DAY, not per record.

        Two things made the per-record "span minus the day's hours" answer wrong, silently:
        a single in/out across a scheduled lunch counted the lunch as worked time (09:00–
        18:00 against 09–13 + 14–18 read as an hour of overtime every day, even for someone
        who left early), and someone who clocked out for lunch had each half compared with
        the WHOLE day, so neither ever showed overtime. So: the schedule's own breaks inside
        a span are not worked time, the day's attendances are netted together in check-in
        order, and each record carries the part of the day's overtime it pushed over.

        The whole page is computed at once: one query for the affected employees' closed
        attendances around these records, merged with the values being written now."""
        Attendance = get_model("Attendance")
        closed = []
        for record in self:
            ci, co = _as_datetime(record.check_in), _as_datetime(record.check_out)
            record.overtime_hours = 0.0
            if ci and co and co > ci and record.employee_id:
                closed.append(record)
        if not closed:
            return

        emp_ids = {r.employee_id for r in closed}
        lo = min(_as_datetime(r.check_in) for r in closed) - timedelta(days=2)
        hi = max(_as_datetime(r.check_out) for r in closed) + timedelta(days=2)
        stored = await Attendance.filter(
            Q(employee__id__in=list(emp_ids)) & Q(check_out__isnull=False)
            & Q(check_in__gte=lo) & Q(check_in__lte=hi)
        ).order_by("check_in ASC", "id ASC").all()
        # The values being written win over what is stored for the same row.
        pending = {r.id: r for r in closed if r.id}
        spans = {}  # employee id -> [(key, check_in, check_out)]
        for row in stored:
            if row.id in pending:
                continue
            ci, co = _as_datetime(row.check_in), _as_datetime(row.check_out)
            if ci and co and co > ci:
                spans.setdefault(row.employee_id, []).append((("db", row.id), ci, co))
        for record in closed:
            key = ("db", record.id) if record.id else ("new", id(record))
            spans.setdefault(record.employee_id, []).append(
                (key, _as_datetime(record.check_in), _as_datetime(record.check_out)))

        overtime = {}  # key -> hours
        for emp_id, emp_spans in spans.items():
            employee = next(r.employee for r in closed if r.employee_id == emp_id)
            await employee.fetch_related("work_schedule", "company")
            schedule = employee.work_schedule
            if not schedule:
                continue  # no expectation to compare against — never guess overtime
            await schedule.fetch_related("lines")
            lines = schedule.lines or []
            holidays = await schedule.get_applicable_holidays(employee.company)
            by_day = {}
            for key, ci, co in emp_spans:
                by_day.setdefault(_local_date(ci, schedule.timezone), []).append((key, ci, co))
            for day, day_spans in by_day.items():
                intervals = schedule.get_available_intervals_on_date(lines, day, holidays=holidays)
                expected = sum((iv[1] - iv[0]).total_seconds() for iv in intervals) / 60.0
                utc = [(_to_utc(iv[0], schedule.timezone), _to_utc(iv[1], schedule.timezone))
                       for iv in intervals]
                breaks = [(utc[i][1], utc[i + 1][0]) for i in range(len(utc) - 1)
                          if utc[i + 1][0] > utc[i][1]]
                done = 0.0
                for key, ci, co in sorted(day_spans, key=lambda s: s[1]):
                    net = (co - ci).total_seconds() / 60.0 - sum(
                        max(0.0, (min(co, b_end) - max(ci, b_start)).total_seconds() / 60.0)
                        for b_start, b_end in breaks)
                    before = max(0.0, done - expected)
                    done += max(0.0, net)
                    overtime[key] = round((max(0.0, done - expected) - before) / 60.0, 2)

        for record in closed:
            key = ("db", record.id) if record.id else ("new", id(record))
            record.overtime_hours = overtime.get(key, 0.0)

    @Model.calculate("check_in", "check_out", "employee")
    async def compute_anomaly(self):
        """Flag a record that's wrong or off-schedule: check-out before check-in
        (Reversed), a period overlapping another of the employee's (Overlapping), or a
        punch outside the day's expected window (Late / Early Leave). Stored so it's
        filterable and reportable; the overlap half is kept fresh across peers by
        :meth:`_resync_anomalies` on every create/update/delete. Advisory only — nothing
        here blocks the save."""
        for record in self:
            record.anomaly = await type(record)._anomaly_for(record)

    async def _anomaly_for(cls, record):
        """The single anomaly value for one record (or None). Integrity issues
        (Reversed → Overlapping) take precedence over punctuality (Late / Early Leave),
        since a self-contradictory or double-booked row can't be trusted for timing."""
        Attendance = get_model("Attendance")
        ci = _as_datetime(record.check_in)
        co = _as_datetime(record.check_out)

        # (1) reversed / non-positive span — decided from this row alone.
        if ci and co and co <= ci:
            return "Reversed"
        if not (record.id and ci):
            return None

        await record.fetch_related("employee")
        emp = record.employee
        if not emp:
            return None

        # (2) overlap: another period for the same employee intersects [ci, end). The
        # filter encodes the interval-overlap test; open records (no check_out) are
        # open-ended and handled by the isnull branch.
        overlap_q = Q(employee=emp.id) & (Q(check_out__isnull=True) | Q(check_out__gt=ci))
        if co is not None:
            overlap_q &= Q(check_in__lt=co)
        candidates = await Attendance.filter(overlap_q).all()
        if any(other.id != record.id for other in candidates):
            return "Overlapping"

        # (3) punctuality vs the day's expected window (schedule, or rostered shift via
        # the scheduling bridge). Compared in UTC — window and punches are both instants.
        window = await cls._expected_window(emp, ci.date())
        if window:
            grace = timedelta(minutes=await cls._grace_minutes(record.company_id))
            win_start, win_end = window
            late = ci > win_start + grace
            early = co is not None and co < win_end - grace
            # The day is judged as a whole: arriving is the FIRST punch of the day and
            # leaving is the LAST. Someone who clocks out for lunch has a morning record that
            # ends at 13:00 and an afternoon one that starts at 14:00 — judged one by one, every
            # such day read "Early Leave" then "Late" while they were exactly on time.
            if late or early:
                day_lo, day_hi = win_start - _DAY_SLACK, win_end + _DAY_SLACK
                same_day = await Attendance.filter(
                    Q(employee=emp.id) & Q(check_in__gte=day_lo) & Q(check_in__lte=day_hi)
                ).all()
                others = [o for o in same_day if o.id != record.id]
                if late and any(_as_datetime(o.check_in) < ci for o in others):
                    late = False
                if early and any(_as_datetime(o.check_in) > ci for o in others):
                    early = False
            if late and early:
                return "Late & Early Leave"
            if late:
                return "Late"
            if early:
                return "Early Leave"
        return None

    async def _expected_window(cls, employee, day):
        """The [start, end] the employee is expected to work on ``day``, as naive UTC — or
        None when there's no expectation (day off, no schedule). Base source is the
        employee's WorkSchedule intervals for that weekday (earliest start … latest end),
        converted from the schedule's timezone to UTC. The scheduling bridge overrides
        this to prefer the day's rostered shift."""
        if not employee:
            return None
        await employee.fetch_related("work_schedule", "company")
        schedule = employee.work_schedule
        if not schedule:
            return None
        await schedule.fetch_related("lines")
        lines = schedule.lines or []
        holidays = await schedule.get_applicable_holidays(employee.company)
        intervals = schedule.get_available_intervals_on_date(lines, day, holidays=holidays)
        if not intervals:
            return None
        starts = [iv[0] for iv in intervals]
        ends = [iv[1] for iv in intervals]
        return _to_utc(min(starts), schedule.timezone), _to_utc(max(ends), schedule.timezone)

    async def _grace_minutes(cls, company_id):
        val = await get_model("Configuration").get_config("hr_attendance_grace_minutes", company_id)
        try:
            return int(val)
        except (TypeError, ValueError):
            return 5

    async def _resync_anomalies(cls, employee_ids, around=None):
        """Recompute the stored anomaly for an employee's records near a change. Only the
        *overlap* half is peer-dependent (Reversed/Late/Early are self-contained), and
        overlaps are temporally local — so bound the refresh to ``around`` (a
        ``(lo, hi)`` datetime span) plus a day of slack, never the whole history."""
        ids = [e for e in set(employee_ids) if e]
        if not ids:
            return
        q = Q(employee__id__in=ids)
        if around and around[0] and around[1]:
            q &= Q(check_in__gte=around[0] - timedelta(days=1)) & Q(check_in__lte=around[1] + timedelta(days=1))
        for rec in await cls.filter(q).all():
            fresh = await cls._anomaly_for(rec)
            if fresh != rec.anomaly:
                # ctx-guarded so this write doesn't recurse back into the resync trigger.
                await cls.update([rec], ctx={"_anomaly_resync": True}, anomaly=fresh)


    async def create(cls, records):
        # Integrity backstop: at most one open attendance per employee. The normal
        # front door is punch() (a toggle), which never trips this; it fires only on
        # a direct/bulk/raced bad insert. Presence is single-threaded — overlapping
        # open records would corrupt the worked/overtime math.
        for record in records:
            if not record.get("check_out"):
                emp = record.get("employee")
                emp_id = _record_id(emp)
                if emp_id:
                    open_att = await cls.filter(employee=emp_id, check_out__isnull=True).first()
                    if open_att:
                        raise UserError("This employee is already checked in.")
        result = await super().create(records)
        await cls._resync([r.employee_id for r in result], around=_affected_span(result))
        return result

    async def update(cls, records, **vals):
        # The span BEFORE the write too: a check-in moved to another day leaves the old
        # day's overtime to be re-netted without it.
        before = _affected_span(records)
        result = await super().update(records, **vals)
        resyncing = bool(records) and records[0].ctx.get("_anomaly_resync")
        if not resyncing:
            emp_ids = [r.employee_id for r in records]
            if vals.get("employee"):
                ev = vals["employee"]
                emp_ids.append(ev if isinstance(ev, int) else ev.id)
            await cls._resync(emp_ids, around=_union_span(before, _affected_span(records)),
                              overtime="check_in" in vals or "check_out" in vals or "employee" in vals)
        return result

    async def delete(cls, records):
        # A deleted record can un-overlap its neighbour — refresh the survivors near it —
        # and a claim auto-drafted from it that nobody has submitted yet goes with it.
        emp_ids = [r.employee_id for r in records]
        span = _affected_span(records)
        await get_model("Overtime").discard_drafts_from(records)
        result = await super().delete(records)
        await cls._resync(emp_ids, around=span)
        return result

    async def _resync(cls, employee_ids, around=None, overtime=True):
        """Everything near a change that depends on its neighbours: the overlap anomaly,
        and the day's overtime (netted across the day's attendances) with the draft claims
        drafted from it."""
        await cls._resync_anomalies(employee_ids, around=around)
        if overtime:
            await cls._resync_overtime(employee_ids, around=around)

    async def _resync_overtime(cls, employee_ids, around=None):
        """Re-net the overtime of an employee's closed attendances around a change and bring
        the claims drafted from them in line. A day's overtime belongs to the whole day, so
        adding, correcting or removing one record can move another's."""
        ids = [e for e in set(employee_ids) if e]
        if not ids or not (around and around[0] and around[1]):
            return
        peers = await cls.filter(
            Q(employee__id__in=ids) & Q(check_out__isnull=False)
            & Q(check_in__gte=around[0] - timedelta(days=1))
            & Q(check_in__lte=around[1] + timedelta(days=1))
        ).all()
        if not peers:
            return
        await cls.recompute(peers, "overtime_hours")
        fresh = await cls.filter(id__in=[p.id for p in peers]).all()
        await get_model("Overtime").sync_from_attendances(fresh)

    @Model.method
    async def action_check_out(cls, records):
        for record in records:
            if record.check_out:
                raise UserError("This attendance is already checked out.")
            await cls.update([record], check_out=_now())

    async def open_attendance(cls, employee):
        """The employee's current open (not-checked-out) attendance, or None."""
        emp_id = _record_id(employee)
        return await cls.filter(employee=emp_id, check_out__isnull=True).order_by("check_in DESC").first()

    async def punch(cls, employee, photo=None, source="Manual"):
        """Toggle clock state — the front door for the terminal / self-service. If the
        employee has an open attendance, check it out; otherwise open one. Returns
        (attendance, action) where action is 'check_in' or 'check_out'.

        `photo` is an optional captured still (File value: 'name;mime;base64,data') and
        `source` tags the record ('Terminal' for terminal punches). On check-in the photo
        lands on the new record's check_in_photo; on check-out it lands on the record
        being closed as check_out_photo.

        A stale open record (older than MAX_SHIFT_HOURS — a forgotten check-out) is
        capped and closed, and the punch opens a fresh check-in instead of closing
        the stale one at 'now' — so the guard never becomes a dead-end."""
        emp_id = _record_id(employee)
        now = _now()
        # Stamp the record with the EMPLOYEE's company, not the punching user's. A terminal
        # punch runs anonymous/elevated (no user), so the company default would otherwise fall
        # back to the first company and misfile a multi-company employee's attendance. Only set
        # it when known — leaving it out lets the required-field default apply.
        company_id = await cls._employee_company_id(employee, emp_id)

        def _check_in_vals():
            vals = {"employee": emp_id, "check_in": now, "check_in_photo": photo, "punch_source": source}
            if company_id:
                vals["company"] = company_id
            return vals

        open_att = await cls.open_attendance(emp_id)
        if open_att:
            ci = _as_datetime(open_att.check_in)
            if (now - ci).total_seconds() / 3600.0 > MAX_SHIFT_HOURS:
                # Forgotten check-out: cap the stale record (no photo — this close isn't
                # a live punch), then open a fresh one carrying the captured photo.
                await cls.update([open_att], check_out=ci + timedelta(hours=MAX_SHIFT_HOURS))
                att = await cls.create(**_check_in_vals())
                return att, "check_in"
            await cls.update([open_att], check_out=now, check_out_photo=photo)
            return open_att, "check_out"
        att = await cls.create(**_check_in_vals())
        return att, "check_in"

    async def _employee_company_id(cls, employee, emp_id):
        """The employee's own company id (the correct owner of their attendance), or None to
        let the company default apply."""
        emp = employee if isinstance(employee, (Model, RecordList)) else None
        if emp is None:
            emp = await get_model("Employee").filter(id=emp_id).first()
        return emp.company_id if emp else None

    async def today_worked_hours(cls, employee):
        """Total worked hours the employee has already banked today (closed periods with a
        check-in dated today, on the employee's company's calendar). Feeds the terminal's
        'goodbye' summary — advisory, so the still-open current period isn't counted."""
        emp_id = _record_id(employee)
        # The instant (UTC) today began where the company is — not UTC's midnight.
        start = await company_day_start(None, await cls._employee_company_id(employee, emp_id))
        rows = await cls.filter(
            employee=emp_id, check_in__gte=start, check_out__isnull=False
        ).all()
        return round(sum(r.worked_hours for r in rows), 2)
