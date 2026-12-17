# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime, timedelta, date as _date


# Human-readable weekday → ISO weekday number (Mon=1 … Sun=7), matching the core
# WorkSchedule convention so availability and schedules speak the same calendar.
_DAY_TO_ISO = {
    "Monday": 1, "Tuesday": 2, "Wednesday": 3, "Thursday": 4,
    "Friday": 5, "Saturday": 6, "Sunday": 7,
}


def _hour_dt(d, hour_float):
    """A date + a 24h decimal hour (e.g. 15.5 = 3:30 PM) → naive datetime."""
    hh = int(hour_float)
    mm = int(round((hour_float - hh) * 60))
    return datetime(d.year, d.month, d.day, hh, mm)


def _readable_hour(hour_float):
    """An hour-of-day float (9.5) as the reader writes a time — "9:30 AM", "09:30"."""
    from datetime import datetime as _dt
    from fullfinity.engine.locale_format import format_time, reader_locale_tag

    hh = int(hour_float or 0)
    mm = int(round(((hour_float or 0) - hh) * 60))
    if mm == 60:
        hh, mm = hh + 1, 0
    # A wall-clock time with no zone of its own: no shift is applied (tz=None).
    return format_time(_dt(2000, 1, 1, hh % 24, mm), reader_locale_tag())


class EmployeeAvailability(Model):
    """A period an employee has declared they cannot work — their **availability
    submission**. Two shapes:

    - **Weekly** — a recurring window on one weekday (e.g. "never Sundays", "not after
      15:00 on Fridays").
    - **Date Range** — a one-off block over a span of dates.

    Approved entries shade the scheduling board (folded into
    ``WorkShift.gantt_nonworking``) and flag any shift landing in them as a conflict,
    and they block an employee from bidding on a shift they can't work. This is a
    standing scheduling *constraint*, distinct from Time Off (which deducts a balance) — a
    specific day off is still a time off request; this captures the ongoing pattern.
    """

    _verbose_name = "Availability"
    # Once a planner has decided it, an availability is what was approved or declined —
    # editing an approved one would change the schedule's constraints without approval.
    # The planner can still decline an approved one that no longer applies.
    _controlled_edits = [{
        "id": "availability_decided",
        "condition": "Q(state__in=['Approved', 'Declined'])",
        "exclusions": ["state"],
        "message": "This availability has already been decided. Submit a new one to change "
                   "it — a planner can decline an approved one that no longer applies.",
    }]
    _name_field = "name"
    _track = True
    _order_by = ["created_date DESC"]
    _collaborate = True
    _follow_fields = ["employee.work_contact"]

    # A summary written for whoever reads it — their language, date order and clock — so it
    # is computed on read rather than saved once in the format of whoever saved it.
    name = Char(max_length=255, description="Availability", calculate="compute_name", store=False)
    employee = ManyToOne(
        "Employee",
        related_name="availabilities",
        on_delete="CASCADE",
        required=True,
        default=lambda self: self._default_employee(),
        description="Employee",
        searchable=True,
    )
    recurrence = Selection(
        choices=["Weekly", "Date Range"],
        default="Weekly",
        description="Recurrence",
        hint="Weekly repeats on one weekday; Date Range blocks a one-off span of dates.",
    )
    weekday = Selection(
        choices=["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
        description="Weekday",
        hint="Which day of the week this applies to (Weekly).",
    )
    all_day = Boolean(
        default=True,
        description="All Day",
        hint="Unavailable the whole day. Turn off to set a time window.",
    )
    start_time = Float(
        default=0.0,
        description="From (hour)",
        hint="Start of the unavailable window as a 24h decimal (e.g. 15.5 = 3:30 PM).",
    )
    end_time = Float(default=0.0, description="To (hour)")
    date_from = Date(description="From")
    date_to = Date(description="To")
    state = Selection(
        choices=["Requested", "Approved", "Declined"],
        default="Requested",
        description="Status",
        hint="Approved availability constrains the schedule; requested is visible to the planner but not yet enforced.",
    )
    reason = Char(max_length=255, description="Reason")
    company = ManyToOne(
        "Company",
        related_name="availabilities",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    async def _default_employee(self):
        """Default the applicant to the current user's own employee record (mirrors
        leave). Stays empty — and required — when the user has no linked employee."""
        env = env_ctx.get()
        if not (env and env.user):
            return None
        return await get_model("Employee").filter(user=env.user.id).first()

    @Model.calculate("recurrence", "weekday", "all_day", "start_time", "end_time", "date_from", "date_to")
    async def compute_name(self):
        for record in self:
            if record._is_all_day():
                window = t("all day")
            else:
                window = t(
                    "{start}–{end}",
                    start=_readable_hour(record.start_time),
                    end=_readable_hour(record.end_time),
                )
            if record.recurrence == "Weekly":
                record.name = t(
                    "Unavailable every {day} ({window})",
                    day=t(record.weekday) if record.weekday else "?",
                    window=window,
                )
            else:
                span = (
                    readable_date_range(record.date_from, record.date_to)
                    if record.date_from and record.date_to else "?"
                )
                record.name = t("Unavailable {span} ({window})", span=span, window=window)

    def _is_all_day(self):
        """True when this rule blocks whole days (explicit all_day, or no real window)."""
        return bool(self.all_day) or not (self.end_time and self.end_time > self.start_time)

    def _rule_bands(self, d0, d1):
        """The ``[start_dt, end_dt]`` datetime bands this single rule imposes over the
        half-open date window ``[d0, d1)``."""
        bands = []
        if self.recurrence == "Weekly":
            if not self.weekday:
                return bands
            iso = _DAY_TO_ISO[self.weekday]
            cur = d0
            while cur < d1:
                if cur.isoweekday() == iso:
                    if self._is_all_day():
                        s = datetime.combine(cur, datetime.min.time())
                        bands.append([s, s + timedelta(days=1)])
                    else:
                        bands.append([_hour_dt(cur, self.start_time), _hour_dt(cur, self.end_time)])
                cur += timedelta(days=1)
        else:
            if not (self.date_from and self.date_to):
                return bands
            start_day = max(self.date_from, d0)
            end_day = min(self.date_to, d1 - timedelta(days=1))
            if end_day < start_day:
                return bands
            if self._is_all_day():
                s = datetime.combine(start_day, datetime.min.time())
                e = datetime.combine(end_day + timedelta(days=1), datetime.min.time())
                bands.append([s, e])
            else:
                cur = start_day
                while cur <= end_day:
                    bands.append([_hour_dt(cur, self.start_time), _hour_dt(cur, self.end_time)])
                    cur += timedelta(days=1)
        return bands

    async def bands_for(cls, employee_id, date_from, date_to):
        """Merged ``[start_dt, end_dt]`` bands from every **approved** availability rule
        for ``employee_id`` over ``[date_from, date_to)``. Consumed by the board shading."""
        if not employee_id:
            return []
        return (await cls.bands_by_employee([employee_id], date_from, date_to)).get(employee_id, [])

    async def bands_by_employee(cls, employee_ids, date_from, date_to):
        """``bands_for`` for many employees in ONE query: ``{employee_id: [[s, e], ...]}``,
        omitting employees with no approved rule. The board asks this for every row at
        once, so its cost stays flat as headcount grows."""
        ids = [i for i in employee_ids if i]
        if not (ids and date_from and date_to):
            return {}
        d0 = _date.fromisoformat(str(date_from)[:10])
        d1 = _date.fromisoformat(str(date_to)[:10])
        out = {}
        for rule in await cls.filter(Q(employee__in=ids) & Q(state="Approved")).all():
            out.setdefault(rule.employee_id, []).extend(rule._rule_bands(d0, d1))
        return out

    async def _overlaps(cls, employee_id, start_dt, end_dt):
        """True if any approved availability rule for the employee overlaps the
        ``[start_dt, end_dt)`` interval — the unavailability half of the bid/conflict guard."""
        if not (employee_id and start_dt and end_dt):
            return False
        bands = await cls.bands_for(employee_id, start_dt.date(), end_dt.date() + timedelta(days=1))
        return any(s < end_dt and e > start_dt for s, e in bands)

    async def create(cls, records):
        for record in records:
            cls._validate_shape(record)
        return await super().create(records)

    @staticmethod
    def _validate_shape(record):
        rec = record.get("recurrence", "Weekly")
        if rec == "Weekly" and not record.get("weekday"):
            raise ValidationError("Pick a weekday for a weekly availability rule.")
        if rec == "Date Range" and not (record.get("date_from") and record.get("date_to")):
            raise ValidationError("Set both From and To dates for a date-range availability rule.")

    @Model.method
    async def action_approve(cls, records):
        WorkShift = get_model("WorkShift")
        for record in records:
            await record.update(state="Approved")
            # An approved constraint can newly clash with existing shifts — reflag them.
            await WorkShift._resync_conflicts([record.employee_id])

    @Model.method
    async def action_decline(cls, records):
        WorkShift = get_model("WorkShift")
        for record in records:
            await record.update(state="Declined")
            # No longer a constraint — clear any conflicts it was causing.
            await WorkShift._resync_conflicts([record.employee_id])
