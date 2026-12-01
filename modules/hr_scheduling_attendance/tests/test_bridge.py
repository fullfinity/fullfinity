# SPDX-License-Identifier: Apache-2.0
import uuid
from datetime import datetime

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

# 2024-01-08 is a plain Monday (avoids the New Year holiday on the 1st).


class TestAttendanceSchedulingBridge(TestCase):
    """With the bridge installed, attendance punctuality is judged against the employee's
    rostered shift for the day, falling back to their work schedule when none exists."""

    async def _schedule(self):
        WS = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")  # Mon–Fri 08:00–16:00
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
        return sched

    async def _emp(self, sched_id):
        return await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", work_schedule=sched_id)

    async def _shift(self, emp, start, end):
        return await get_model("WorkShift").create([{
            "employee": emp.id, "state": "Published",
            "start_datetime": start, "end_datetime": end,
        }])

    async def _att(self, emp, ci, co=None):
        return await get_model("Attendance").create(employee=emp.id, check_in=ci, check_out=co)

    async def _anomaly(self, att):
        return (await get_model("Attendance").filter(id=att.id).first()).anomaly

    async def test_clean_against_rostered_shift_not_schedule(self):
        # Schedule is 08:00–16:00, but the employee is rostered the afternoon 14:00–22:00.
        emp = await self._emp((await self._schedule()).id)
        await self._shift(emp, datetime(2024, 1, 8, 14, 0), datetime(2024, 1, 8, 22, 0))
        # Working the rostered shift exactly is clean — though it would be "Late" vs 08:00.
        att = await self._att(emp, datetime(2024, 1, 8, 14, 0), datetime(2024, 1, 8, 22, 0))
        self.assertIsNone(await self._anomaly(att))

    async def test_late_against_rostered_shift(self):
        emp = await self._emp((await self._schedule()).id)
        await self._shift(emp, datetime(2024, 1, 8, 14, 0), datetime(2024, 1, 8, 22, 0))
        att = await self._att(emp, datetime(2024, 1, 8, 14, 30), datetime(2024, 1, 8, 22, 0))
        self.assertEqual(await self._anomaly(att), "Late")

    async def test_falls_back_to_schedule_without_shift(self):
        # No shift rostered → the 08:00–16:00 schedule applies; 08:30 is late.
        emp = await self._emp((await self._schedule()).id)
        att = await self._att(emp, datetime(2024, 1, 8, 8, 30), datetime(2024, 1, 8, 16, 0))
        self.assertEqual(await self._anomaly(att), "Late")

    async def test_rostering_a_shift_resyncs_existing_attendance(self):
        # On time vs the 08:00 schedule; rostering a 14:00–22:00 shift re-flags the punch.
        emp = await self._emp((await self._schedule()).id)
        att = await self._att(emp, datetime(2024, 1, 8, 8, 0), datetime(2024, 1, 8, 16, 0))
        self.assertIsNone(await self._anomaly(att))
        await self._shift(emp, datetime(2024, 1, 8, 14, 0), datetime(2024, 1, 8, 22, 0))
        # The shift's create resynced the attendance: left 16:00, shift ends 22:00 → early.
        self.assertEqual(await self._anomaly(att), "Early Leave")
