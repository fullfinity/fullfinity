# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from datetime import date, datetime, timedelta

from ..timezones import TIMEZONE_CHOICES, zone_name


# Maps the human-readable WorkScheduleLine.day_of_week to its ISO weekday number
# (date.isoweekday(): 1=Monday … 7=Sunday) used for interval/date matching.
DAY_NAME_TO_ISO = {
    "Monday": 1,
    "Tuesday": 2,
    "Wednesday": 3,
    "Thursday": 4,
    "Friday": 5,
    "Saturday": 6,
    "Sunday": 7,
}


def _hour_to_dt(d, hour_float):
    """Convert a date + float hour (e.g. 14.5 = 2:30 PM) to a naive datetime."""
    hours = int(hour_float)
    minutes = int(round((hour_float - hours) * 60))
    return datetime(d.year, d.month, d.day, hours, minutes)


def _holiday_blocks_on_date(holidays, target_date):
    """
    Build the list of (block_start_dt, block_end_dt) non-working windows that the
    given holidays impose on target_date. A full-day holiday blocks the whole
    calendar day; a half-day holiday (start_time/end_time set) blocks that window.
    """
    blocks = []
    for h in holidays or []:
        if not h.covers_date(target_date):
            continue
        # Half-day closure only when a real window is set (end after start);
        # anything else (times unset/None, or stored 0.0) is a full-day closure.
        start_t, end_t = h.start_time, h.end_time
        if start_t is not None and end_t is not None and end_t > start_t:
            blocks.append((_hour_to_dt(target_date, start_t), _hour_to_dt(target_date, end_t)))
        else:
            day_start = datetime(target_date.year, target_date.month, target_date.day)
            blocks.append((day_start, day_start + timedelta(days=1)))
    return blocks


def _subtract_blocks(intervals, blocks):
    """
    Subtract non-working windows from available intervals. Each interval is
    (start_dt, end_dt, shift, capacity_factor); a block may trim an interval or
    split it in two. Returns the surviving intervals, sorted by start.
    """
    if not blocks:
        return intervals
    result = []
    for (s, e, shift, cap) in intervals:
        segments = [(s, e)]
        for (bs, be) in blocks:
            next_segments = []
            for (ss, se) in segments:
                if be <= ss or bs >= se:
                    next_segments.append((ss, se))  # no overlap
                    continue
                if bs > ss:
                    next_segments.append((ss, bs))  # piece before the block
                if be < se:
                    next_segments.append((be, se))  # piece after the block
            segments = next_segments
        for (ss, se) in segments:
            if se > ss:
                result.append((ss, se, shift, cap))
    result.sort(key=lambda x: x[0])
    return result


class WorkingCalendar:
    """A schedule's working time with its lines and holidays already loaded, for code that
    asks "how much working time lies between these two moments" many times over — a bill
    priced by working days, a payslip counting them.

    Built by ``WorkSchedule.working_calendar()``. Days are the schedule's own calendar days
    (its timezone), and a day's weight is its scheduled minutes, holidays subtracted; capacity
    factors are ignored — a working day is a day whoever staffs it.
    """

    def __init__(self, schedule, lines, holidays):
        self.schedule = schedule
        self._lines = lines
        self._holidays = holidays
        self._day_cache = {}

    def _intervals(self, day):
        if day not in self._day_cache:
            self._day_cache[day] = [
                (s, e)
                for (s, e, _shift, _factor) in self.schedule.get_available_intervals_on_date(
                    self._lines, day, holidays=self._holidays
                )
                if e > s
            ]
        return self._day_cache[day]

    def is_working_day(self, day) -> bool:
        """Whether ``day`` (a date) has any scheduled working time."""
        return bool(self._intervals(day))

    def count_days(self, d_from, d_to) -> int:
        """Working days from ``d_from`` to ``d_to``, both dates inclusive."""
        n, day = 0, d_from
        while day <= d_to:
            if self.is_working_day(day):
                n += 1
            day += timedelta(days=1)
        return n

    def days_between(self, start, end) -> float:
        """Working days in ``[start, end)`` between two instants (naive UTC or aware).

        A working day the span covers completely counts 1; one it covers in part counts the
        share of that day's scheduled minutes inside the span; a day off counts nothing. So a
        Friday-noon-to-Monday-noon span on an 08:00–17:00 week is half a Friday and half a
        Monday — one working day.
        """
        if start is None or end is None or end <= start:
            return 0.0
        wall_start = self.schedule.utc_to_wall(start)
        wall_end = self.schedule.utc_to_wall(end)
        total = 0.0
        day = wall_start.date()
        while day <= wall_end.date():
            intervals = self._intervals(day)
            minutes = sum((e - s).total_seconds() for s, e in intervals)
            if minutes > 0:
                covered = sum(
                    max(0.0, (min(e, wall_end) - max(s, wall_start)).total_seconds())
                    for s, e in intervals
                )
                total += covered / minutes
            day += timedelta(days=1)
        return total


class WorkSchedule(Model):
    """
    Work Schedule - defines when a resource is available.

    A schedule contains WorkScheduleLines that define repeating time blocks
    per day of the week, optionally grouped by Shift. Used by work centers,
    and can be reused by HR, projects, or any module that needs availability.

    Handles edge cases:
    - Night shifts crossing midnight (start_time > end_time)
    - Multiple shifts per day
    - Different hours per weekday
    """

    _verbose_name = "Work Schedule"
    _order_by = ["name ASC"]

    name = Char(
        max_length=255,
        required=True,
        description="Schedule Name",
        hint="E.g., 'Standard 8-5', 'Factory 24/7', '2-Shift Operation'",
    )
    active = Boolean(default=True, description="Active")

    timezone = Selection(
        choices=TIMEZONE_CHOICES,
        default="UTC",
        description="Timezone",
        hint="Timezone for schedule times.",
    )

    company = ManyToOne(
        "Company",
        related_name="work_schedules",
        description="Company",
        on_delete="CASCADE",
    )

    # Computed
    hours_per_week = Float(
        default=0.0,
        description="Hours per Week",
        calculate="compute_hours_per_week",
        store=True,
    )

    @Model.calculate("lines")
    async def compute_hours_per_week(self):
        """Sum up all schedule line durations for a full week."""
        for record in self:
            total = 0.0
            for line in record.lines or []:
                total += line.get_duration_hours()
            record.hours_per_week = total

    async def get_applicable_holidays(self, company=None):
        """
        Fetch the holidays that affect this schedule on any date: its own
        schedule-specific holidays plus company-wide ones (schedule empty).

        A company-wide holiday applies if its company matches (or it has no
        company, meaning all companies). Pass `company` to scope the company-wide
        set to a specific company (e.g. the consuming work center's company);
        defaults to this schedule's own company.
        """
        Holiday = get_model("WorkScheduleHoliday")
        if company is None:
            await self.fetch_related("company")
            company = self.company

        global_q = Q(schedule__isnull=True)
        if company is not None:
            global_q = global_q & (Q(company__isnull=True) | Q(company=company))
        else:
            global_q = global_q & Q(company__isnull=True)

        return await Holiday.filter((Q(schedule=self) | global_q) & Q(active=True)).all()

    async def working_calendar(self, company=None):
        """This schedule's working time, lines and holidays loaded once — the answer to "how
        many working days lie between two moments" (see ``WorkingCalendar``). ``company``
        scopes the company-wide holidays, as in ``get_applicable_holidays``."""
        # Shifts are not loaded: they only carry a capacity factor, which a working day
        # ignores.
        await self.fetch_related("lines")
        holidays = await self.get_applicable_holidays(company=company)
        return WorkingCalendar(self, list(self.lines or []), holidays)

    def get_available_intervals_on_date(self, lines, target_date, holidays=None, busy=None):
        """
        Get all available time intervals on a specific date.

        Returns a list of (start_datetime, end_datetime, shift, capacity_factor)
        tuples for the given date, properly handling night shifts that cross midnight.
        Any holidays/closures covering the date are subtracted (full-day removes all
        intervals; half-day trims/splits them).

        Args:
            lines: pre-fetched WorkScheduleLines for this schedule
            target_date: date to get intervals for
            holidays: optional pre-fetched WorkScheduleHoliday records (from
                get_applicable_holidays). When omitted, no closures are applied and
                behaviour is identical to the weekly pattern alone.
            busy: optional ``[start_dt, end_dt]`` bands during which the resource is
                already fully committed — subtracted exactly like a closure. The
                calendar does not know what makes a resource busy (booked work, a
                machine down, a leave); it only removes the windows it is handed.

        Returns:
            List of (start_dt, end_dt, shift, capacity_factor) tuples, sorted by start
        """
        target_weekday = target_date.isoweekday()  # 1=Monday ... 7=Sunday
        # Also need previous day for night shifts crossing into this date
        prev_weekday = target_date.isoweekday() - 1
        if prev_weekday == 0:
            prev_weekday = 7
        prev_date = target_date - timedelta(days=1)

        intervals = []

        for line in lines or []:
            line_day = DAY_NAME_TO_ISO.get(line.day_of_week, 0)
            start_h = line.start_time or 0.0
            end_h = line.end_time or 0.0
            crosses_midnight = end_h <= start_h

            shift = getattr(line, "_shift_obj", None)
            capacity_factor = shift.capacity_factor if shift else 1.0

            if crosses_midnight:
                # Night shift: e.g., 23:00 - 07:00
                # Part 1: belongs to the START day (23:00 - 00:00)
                if line_day == target_weekday:
                    start_dt = self._float_to_datetime(target_date, start_h)
                    end_dt = self._float_to_datetime(target_date + timedelta(days=1), 0.0)
                    intervals.append((start_dt, end_dt, shift, capacity_factor))

                # Part 2: bleeds into NEXT day (00:00 - 07:00)
                # This line started on prev_day and bleeds into target_date
                if line_day == prev_weekday:
                    start_dt = self._float_to_datetime(target_date, 0.0)
                    end_dt = self._float_to_datetime(target_date, end_h)
                    intervals.append((start_dt, end_dt, shift, capacity_factor))
            else:
                # Normal shift: e.g., 08:00 - 16:00
                if line_day == target_weekday:
                    start_dt = self._float_to_datetime(target_date, start_h)
                    end_dt = self._float_to_datetime(target_date, end_h)
                    intervals.append((start_dt, end_dt, shift, capacity_factor))

        # Sort by start time
        intervals.sort(key=lambda x: x[0])

        # Subtract holidays / closures covering this date
        if holidays:
            blocks = _holiday_blocks_on_date(holidays, target_date)
            intervals = _subtract_blocks(intervals, blocks)

        # Subtract windows the resource is already committed for. Bands are absolute
        # datetimes and may span days; `_subtract_blocks` clips whatever overlaps.
        if busy:
            intervals = _subtract_blocks(intervals, busy)

        return intervals

    def get_available_minutes_on_date(self, lines, target_date, holidays=None, busy=None):
        """Get total available minutes on a date from schedule lines (minus closures
        and any `busy` bands)."""
        intervals = self.get_available_intervals_on_date(
            lines, target_date, holidays=holidays, busy=busy
        )
        total = 0.0
        for start_dt, end_dt, shift, capacity_factor in intervals:
            minutes = (end_dt - start_dt).total_seconds() / 60.0
            total += minutes * capacity_factor
        return total

    @staticmethod
    def as_naive_utc(value):
        """A stored or computed datetime as naive UTC — the one form bands are compared in."""
        from datetime import timezone as _tz

        if value is None or value.tzinfo is None:
            return value
        return value.astimezone(_tz.utc).replace(tzinfo=None)

    @staticmethod
    def wall_bands_to_utc(bands, zone_choice):
        """Wall-clock bands → naive UTC.

        `nonworking_bands` speaks the schedule's own clock — "08:00–16:00" means 08:00 where
        the schedule runs — and leave is whole local days. A screen showing them in the
        viewer's zone has to know which instant that is; read as UTC, every shade sat off by
        the zone's offset (a Dubai team's day started at noon on the calendar). `zone_choice`
        is a stored timezone choice (the schedule's, else the person's).
        """
        from datetime import timezone as _tz
        from fullfinity.engine.locale_format import resolve_timezone

        zone = resolve_timezone(zone_name(zone_choice))
        if zone is None:
            return [[s, e] for s, e in bands]
        return [
            [s.replace(tzinfo=zone).astimezone(_tz.utc).replace(tzinfo=None),
             e.replace(tzinfo=zone).astimezone(_tz.utc).replace(tzinfo=None)]
            for s, e in bands
        ]

    @staticmethod
    def iso_bands(bands):
        """Naive-UTC bands → the `[[iso_start, iso_end], …]` a calendar or board shades."""
        return [[s.isoformat(), e.isoformat()] for s, e in bands]

    @staticmethod
    def merge_time_bands(bands):
        """Merge overlapping/adjacent ``[start_dt, end_dt]`` pairs into a sorted,
        minimal set. Shared so any resource can combine its own unavailability (e.g.
        leaves, downtime) with schedule off-hours without re-implementing the merge."""
        merged = []
        for s, e in sorted(bands, key=lambda b: b[0]):
            if merged and s <= merged[-1][1]:
                if e > merged[-1][1]:
                    merged[-1][1] = e
            else:
                merged.append([s, e])
        return merged

    @staticmethod
    def saturated_bands(bands, capacity=1):
        """The windows in which `capacity` parallel slots are ALL taken.

        A resource that can run several things at once is only unavailable where the
        number of overlapping commitments reaches its capacity — one booking on a
        three-slot work centre blocks nothing. A sweep over the start/end events counts
        concurrency and emits the saturated stretches, merged and sorted, in the same
        ``[start_dt, end_dt]`` shape `merge_time_bands` returns. With capacity 1 this
        IS `merge_time_bands`, which is why both live here: one algorithm answering
        "when is this resource unavailable", not one per caller.
        """
        capacity = max(1, int(capacity or 1))
        events = []
        for s, e in bands:
            if s is None or e is None or e <= s:
                continue
            events.append((s, 1))
            events.append((e, -1))
        if not events:
            return []
        # Ends before starts at the same instant: a booking finishing exactly when the
        # next begins does not stack, so a full work centre does not report a
        # zero-length saturated band between two back-to-back operations.
        events.sort(key=lambda ev: (ev[0], ev[1]))

        out, depth, open_at = [], 0, None
        for at, delta in events:
            was_full = depth >= capacity
            depth += delta
            now_full = depth >= capacity
            if now_full and not was_full:
                open_at = at
            elif was_full and not now_full and open_at is not None:
                if at > open_at:
                    out.append([open_at, at])
                open_at = None
        return WorkSchedule.merge_time_bands(out)

    async def nonworking_bands(self, date_from, date_to, company=None):
        """This schedule's non-working datetime bands over ``[date_from, date_to)``:
        the complement of its working intervals (off-hours) plus applicable holidays.

        The single home of the "resource is unavailable" algorithm — every resource
        that owns a WorkSchedule (User, Employee, WorkCenter) reuses this and layers on
        its own extras (leaves, maintenance downtime, …). ``date_from``/``date_to`` may
        be ``date`` or ISO date string. Returns a merged, sorted list of
        ``[start_dt, end_dt]`` pairs; callers add extras and serialize.
        """
        if not date_from or not date_to:
            return []
        d0 = date.fromisoformat(str(date_from)[:10])
        d1 = date.fromisoformat(str(date_to)[:10])

        await self.fetch_related("lines")
        lines = self.lines or []
        for line in lines:
            await line.fetch_related("shift")
            line._shift_obj = line.shift
        holidays = await self.get_applicable_holidays(company=company)

        raw = []
        cur = d0
        while cur < d1:
            day_start = datetime.combine(cur, datetime.min.time())
            day_end = day_start + timedelta(days=1)
            intervals = self.get_available_intervals_on_date(lines, cur, holidays=holidays)
            work = sorted((s, e) for (s, e, _shift, _factor) in intervals)
            cursor = day_start
            for s, e in work:
                if s > cursor:
                    raw.append([cursor, s])
                if e > cursor:
                    cursor = e
            if cursor < day_end:
                raw.append([cursor, day_end])
            cur = cur + timedelta(days=1)

        return self.merge_time_bands(raw)

    def _zone(self):
        from fullfinity.engine.locale_format import resolve_timezone

        return resolve_timezone(zone_name(self.timezone))

    def wall_to_utc(self, value):
        """A wall-clock datetime on this schedule's clock → naive UTC (an instant to store)."""
        from datetime import timezone as _tz

        zone = self._zone()
        if zone is None or value is None:
            return value
        return value.replace(tzinfo=zone).astimezone(_tz.utc).replace(tzinfo=None)

    def utc_to_wall(self, value):
        """An instant (naive UTC, or aware) → wall-clock time on this schedule's clock — the
        form every interval and slot method here takes."""
        from datetime import timezone as _tz

        zone = self._zone()
        value = self.as_naive_utc(value)
        if zone is None or value is None:
            return value
        return value.replace(tzinfo=_tz.utc).astimezone(zone).replace(tzinfo=None)

    def find_next_available_slot(self, lines, after_dt, duration_minutes, max_days=90,
                                 holidays=None, busy=None):
        """
        Find the next available time slot that can fit the given duration.

        Searches forward from after_dt through schedule intervals until
        it finds a slot with enough contiguous time. Holidays/closures are
        skipped (the days they cover yield no intervals).

        Args:
            lines: pre-fetched WorkScheduleLines
            after_dt: datetime to start searching from
            duration_minutes: required duration in minutes
            max_days: maximum days to search forward
            holidays: optional pre-fetched WorkScheduleHoliday records
            busy: optional ``[start_dt, end_dt]`` bands the resource is already
                committed for; the slot returned never overlaps one

        Returns:
            (start_datetime, end_datetime, shift) or None if not found
        """
        search_date = after_dt.date()

        for _ in range(max_days):
            intervals = self.get_available_intervals_on_date(
                lines, search_date, holidays=holidays, busy=busy
            )

            for start_dt, end_dt, shift, capacity_factor in intervals:
                # Skip intervals that are entirely before our search start
                effective_start = max(start_dt, after_dt)
                if effective_start >= end_dt:
                    continue

                available_minutes = (end_dt - effective_start).total_seconds() / 60.0
                adjusted_minutes = available_minutes * capacity_factor

                if adjusted_minutes >= duration_minutes:
                    # Adjust actual duration for capacity factor
                    actual_minutes = duration_minutes / capacity_factor if capacity_factor > 0 else duration_minutes
                    slot_end = effective_start + timedelta(minutes=actual_minutes)
                    return (effective_start, slot_end, shift)

            search_date += timedelta(days=1)

        return None

    def schedule_backward(self, lines, deadline_dt, duration_minutes, max_days=90,
                          holidays=None, busy=None):
        """
        Schedule backward from a deadline to find the latest possible start.

        Searches backward from deadline_dt through schedule intervals. Holidays/
        closures are skipped (the days they cover yield no intervals).

        Args:
            lines: pre-fetched WorkScheduleLines
            deadline_dt: datetime deadline (must finish by this time)
            duration_minutes: required duration in minutes
            max_days: maximum days to search backward
            holidays: optional pre-fetched WorkScheduleHoliday records
            busy: optional ``[start_dt, end_dt]`` bands the resource is already
                committed for; the slot returned never overlaps one

        Returns:
            (start_datetime, end_datetime, shift) or None if not found
        """
        search_date = deadline_dt.date()

        for _ in range(max_days):
            intervals = self.get_available_intervals_on_date(
                lines, search_date, holidays=holidays, busy=busy
            )

            # Search intervals in reverse order (latest first)
            for start_dt, end_dt, shift, capacity_factor in reversed(intervals):
                effective_end = min(end_dt, deadline_dt)
                if effective_end <= start_dt:
                    continue

                available_minutes = (effective_end - start_dt).total_seconds() / 60.0
                adjusted_minutes = available_minutes * capacity_factor

                if adjusted_minutes >= duration_minutes:
                    actual_minutes = duration_minutes / capacity_factor if capacity_factor > 0 else duration_minutes
                    slot_start = effective_end - timedelta(minutes=actual_minutes)
                    return (slot_start, effective_end, shift)

            search_date -= timedelta(days=1)

        return None

    def add_working_hours(self, lines, start_dt, hours, holidays=None, max_days=365):
        """Advance `hours` of *available* working time forward from start_dt and
        return the datetime reached — skipping non-working time (nights, weekends,
        closures). This is the SLA-clock primitive: "4 business hours from now" lands
        on the next working moment 4 open hours away, not 4 wall-clock hours.

        Unlike find_next_available_slot (which fits one contiguous block and scales by
        capacity), this *accumulates* elapsed open time across intervals and ignores
        capacity_factor — an SLA hour is an hour regardless of crew size.

        Returns start_dt if hours <= 0, or None if it can't be reached within max_days.
        """
        if not hours or hours <= 0:
            return start_dt

        remaining = timedelta(hours=hours)
        search_date = start_dt.date()

        for _ in range(max_days):
            intervals = self.get_available_intervals_on_date(lines, search_date, holidays=holidays)
            for interval_start, interval_end, _shift, _cap in intervals:
                seg_start = max(interval_start, start_dt)
                if seg_start >= interval_end:
                    continue  # interval is entirely before start_dt
                segment = interval_end - seg_start
                if segment >= remaining:
                    return seg_start + remaining
                remaining -= segment
            search_date += timedelta(days=1)

        return None

    def _float_to_datetime(cls, d, hour_float):
        """Convert a date and float hour (e.g. 14.5 = 2:30 PM) to datetime."""
        hours = int(hour_float)
        minutes = int((hour_float - hours) * 60)
        return datetime(d.year, d.month, d.day, hours, minutes)
