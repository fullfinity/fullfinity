# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from datetime import date, datetime, timedelta


class UserHr(Model):
    """hr enriches the per-user calendar non-working shading.

    The core ``User.calendar_nonworking`` shades off-hours + holidays from
    ``User.work_schedule``. hr makes it employment-aware: it sources the schedule from
    the user's Employee record (the authoritative employment schedule, falling back to
    the user's own) — reusing the core ``WorkSchedule.nonworking_bands`` algorithm
    rather than re-deriving it.

    Approved time off is folded in on top by hr_timeoff, through the
    ``_approved_time_off_ranges`` hook below. Time Off is a separate app a business may
    never install, so hr itself must not name ``TimeOffRequest``.
    """

    __inherit__ = "User"

    async def _approved_time_off_ranges(cls, employee, date_from, date_to):
        """Approved time-off ranges for ``employee`` overlapping [date_from, date_to],
        as ``[(start_date, end_date), …]`` — inclusive of both ends, unclipped.

        Base hr has no concept of time off, so nothing is subtracted; hr_timeoff overrides
        this. Callers clip the range to their own window, because the two below differ on
        whether the window's final day counts.
        """
        return []

    async def update(cls, records, **vals):
        """Keep each linked employee's timezone mirrored to their user: a timezone change
        on the user propagates to the employees pointing at it. (Employees with no user
        keep the timezone set directly on them.)

        Only a zone the person CHOSE. One their device reported (`User.adopt_device_timezone`
        writes it with `timezone_auto=True`) is where they happen to be today — a laptop on a
        business trip — and the employee's zone drives their work schedule and attendance,
        which must not move with it."""
        result = await super().update(records, **vals)
        if vals.get("timezone") and not vals.get("timezone_auto"):
            Employee = get_model("Employee")
            for record in records:
                emps = await Employee.filter(user=record.id).all()
                if emps:
                    # Employee.update won't re-mirror (no `user` in the write), so no loop.
                    await Employee.update(emps, timezone=vals["timezone"])
        return result

    async def work_schedule_for(cls, user):
        """The employment schedule and company when the user is an employee, else their own."""
        schedule, company = await super().work_schedule_for(user)
        emp = await get_model("Employee").filter(user=user.id).first()
        if emp:
            await emp.fetch_related("work_schedule", "company")
            if emp.work_schedule:
                schedule = emp.work_schedule
            if emp.company:
                company = emp.company
        return schedule, company

    async def unavailable_intervals(cls, user, date_from, date_to):
        """Fold a *given* staff member's approved time off into the per-user
        unavailability seam — booking flows subtract it and calendar/board shading draws it
        (``User.nonworking_utc``). Full-day bands over each range's clipped extent; the
        window's final day counts, which only ever adds shading past the visible edge.
        """
        bands = await super().unavailable_intervals(user, date_from, date_to)
        if not user or not date_from or not date_to:
            return bands
        emp = await get_model("Employee").filter(user=user.id).first()
        if not emp:
            return bands
        d0 = date.fromisoformat(str(date_from)[:10])
        d1 = date.fromisoformat(str(date_to)[:10])
        for leave_from, leave_to in await cls._approved_time_off_ranges(emp, d0, d1):
            ls = max(leave_from, d0)
            le = min(leave_to, d1)
            if ls <= le:
                bands.append([
                    datetime.combine(ls, datetime.min.time()),
                    datetime.combine(le + timedelta(days=1), datetime.min.time()),
                ])
        return bands
