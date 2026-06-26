from fullfinity.engine.base import *
from datetime import datetime, timezone, date, timedelta

# An open attendance older than this is treated as a forgotten check-out and
# capped here rather than accruing an absurd span. Generous enough for any single
# shift; make it a company setting if a site needs a different cap.
MAX_SHIFT_HOURS = 16


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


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
        description="Company",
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

    @Model.calculate("check_in", "check_out", "employee")
    async def compute_overtime_hours(self):
        for record in self:
            ci = _as_datetime(record.check_in)
            co = _as_datetime(record.check_out)
            if not (ci and co and co > ci):
                record.overtime_hours = 0.0
                continue
            worked_minutes = (co - ci).total_seconds() / 60.0

            await record.fetch_related("employee")
            emp = record.employee
            schedule = None
            if emp:
                await emp.fetch_related("work_schedule", "company")
                schedule = emp.work_schedule
            if not schedule:
                # No schedule → no expectation to compare against; don't guess overtime.
                record.overtime_hours = 0.0
                continue

            await schedule.fetch_related("lines")
            lines = schedule.lines or []
            holidays = await schedule.get_applicable_holidays(emp.company)
            day = ci.date() if isinstance(ci, (datetime, date)) else _as_datetime(ci).date()
            expected_minutes = schedule.get_available_minutes_on_date(lines, day, holidays=holidays)

            overtime_minutes = max(0.0, worked_minutes - expected_minutes)
            record.overtime_hours = round(overtime_minutes / 60.0, 2)

    async def create(cls, records):
        # Integrity backstop: at most one open attendance per employee. The normal
        # front door is punch() (a toggle), which never trips this; it fires only on
        # a direct/bulk/raced bad insert. Presence is single-threaded — overlapping
        # open records would corrupt the worked/overtime math.
        for record in records:
            if not record.get("check_out"):
                emp = record.get("employee")
                emp_id = emp.id if hasattr(emp, "id") else emp
                if emp_id:
                    open_att = await cls.filter(employee=emp_id, check_out__isnull=True).first()
                    if open_att:
                        raise UserError("This employee is already checked in.")
        return await super().create(records)

    @Model.method
    async def action_check_out(cls, records):
        for record in records:
            if record.check_out:
                raise UserError("This attendance is already checked out.")
            await cls.update([record], check_out=_now())
            await cls._draft_overtime(record.id)

    async def _draft_overtime(cls, attendance_id):
        """After a check-out is recorded, draft an overtime claim for any hours worked
        beyond the schedule. Re-reads the record so the stored overtime_hours reflects
        the just-set check_out before the (draft, never auto-approved) claim is created."""
        fresh = await cls.filter(id=attendance_id).first()
        if fresh:
            await get_model("Overtime").draft_from_attendance(fresh)

    async def open_attendance(cls, employee):
        """The employee's current open (not-checked-out) attendance, or None."""
        emp_id = employee.id if hasattr(employee, "id") else employee
        return await cls.filter(employee=emp_id, check_out__isnull=True).order_by("check_in DESC").first()

    async def punch(cls, employee):
        """Toggle clock state — the front door for kiosk / self-service. If the
        employee has an open attendance, check it out; otherwise open one. Returns
        (attendance, action) where action is 'check_in' or 'check_out'.

        A stale open record (older than MAX_SHIFT_HOURS — a forgotten check-out) is
        capped and closed, and the punch opens a fresh check-in instead of closing
        the stale one at 'now' — so the guard never becomes a dead-end."""
        emp_id = employee.id if hasattr(employee, "id") else employee
        now = _now()
        open_att = await cls.open_attendance(emp_id)
        if open_att:
            ci = _as_datetime(open_att.check_in)
            if (now - ci).total_seconds() / 3600.0 > MAX_SHIFT_HOURS:
                # Forgotten check-out: cap the stale record, then open a fresh one.
                await cls.update([open_att], check_out=ci + timedelta(hours=MAX_SHIFT_HOURS))
                await cls._draft_overtime(open_att.id)
                att = await cls.create(employee=emp_id, check_in=now)
                return att, "check_in"
            await cls.update([open_att], check_out=now)
            await cls._draft_overtime(open_att.id)
            return open_att, "check_out"
        att = await cls.create(employee=emp_id, check_in=now)
        return att, "check_in"
