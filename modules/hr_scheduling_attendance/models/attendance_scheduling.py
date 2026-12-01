# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from datetime import datetime, timedelta


class AttendanceScheduling(Model):
    """Bridge: when Employee Scheduling is installed, an attendance's expected window is
    the employee's **rostered shift** for that day, not just their recurring work
    schedule — so Late / Early Leave are measured against what they were actually
    rostered to work. Falls back to the schedule when there's no published shift that day.

    Shift times and check-ins are both stored in UTC, so no timezone conversion is needed
    here (the base schedule path converts from the schedule's timezone; this doesn't).
    """

    __inherit__ = "Attendance"

    async def _expected_window(cls, employee, day):
        if employee:
            WorkShift = get_model("WorkShift")
            day_start = datetime(day.year, day.month, day.day)
            day_end = day_start + timedelta(days=1)
            shifts = await WorkShift.filter(
                Q(employee=employee.id)
                & Q(state="Published")
                & Q(start_datetime__gte=day_start)
                & Q(start_datetime__lt=day_end)
            ).all()
            spans = [(s.start_datetime, s.end_datetime) for s in shifts if s.start_datetime and s.end_datetime]
            if spans:
                # The outer window across the day's shifts (covers split shifts): first
                # start … last end — the right coarse measure for arrived-late / left-early.
                return (min(s for s, _ in spans), max(e for _, e in spans))
        return await super()._expected_window(employee, day)


class WorkShiftAttendanceSync(Model):
    """Re-rostering a shift changes what 'on time' means for that employee that day, so
    refresh the affected attendances' stored anomaly whenever a shift is created, moved,
    or removed (composed on top of Scheduling's own conflict resync via ``super()``)."""

    __inherit__ = "WorkShift"

    async def _resync_shift_attendance(cls, snapshots):
        # snapshots: list of (employee_id, start_datetime, end_datetime)
        Attendance = get_model("Attendance")
        by_emp = {}
        for emp_id, start, end in snapshots:
            if not (emp_id and start):
                continue
            hi = end or start
            if emp_id in by_emp:
                lo0, hi0 = by_emp[emp_id]
                by_emp[emp_id] = (min(lo0, start), max(hi0, hi))
            else:
                by_emp[emp_id] = (start, hi)
        # The planner moving a shift is not reading anyone's attendance — they may not be
        # allowed to — but the stored Late / Early Leave flags it affects must follow the
        # roster regardless. Same narrow elevate() as the order's delivery cascade.
        with elevate():
            for emp_id, (lo, hi) in by_emp.items():
                await Attendance._resync_anomalies([emp_id], around=(lo, hi))

    async def create(cls, records):
        result = await super().create(records)
        await cls._resync_shift_attendance([(s.employee_id, s.start_datetime, s.end_datetime) for s in result])
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        await cls._resync_shift_attendance([(s.employee_id, s.start_datetime, s.end_datetime) for s in records])
        return result

    async def delete(cls, records):
        # Capture before the rows go away — a removed shift falls back to the schedule.
        snapshots = [(s.employee_id, s.start_datetime, s.end_datetime) for s in records]
        result = await super().delete(records)
        await cls._resync_shift_attendance(snapshots)
        return result
