# SPDX-License-Identifier: Apache-2.0
"""A work centre's schedule is read on its own clock; its slots are instants.

The schedule's hours and slot methods are wall-clock ("08:00–16:00" where the plant runs — the
documented contract), while a work order's start and the bookings it must not overlap are stored in
UTC. The work centre passed UTC straight in, so a Dubai plant's
08:00 became 08:00 UTC — every operation four hours late, able to run past the shift, and checked
against bookings at the wrong hours.

Run: ./fullfinity-server -c config.yaml test --module mrp -k test_work_center_timezone
"""
from datetime import datetime
from unittest import mock

from fullfinity.engine.base import get_model

from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase

MONDAY_MIDNIGHT_UTC = datetime(2026, 6, 22, 0, 0)


class TestWorkCenterTimezone(MRPTestBase):
    async def _centre(self, zone):
        schedule = (await get_model("WorkSchedule").create(name=f"Plant {zone}", timezone=zone))[0]
        await get_model("WorkScheduleLine").create(
            schedule=schedule.id, day_of_week="Monday", start_time=8.0, end_time=16.0)
        centre = (await get_model("WorkCenter").create(
            name=f"Press {zone}", capacity=1.0, schedule=schedule.id))[0]
        return centre, schedule

    async def test_a_dubai_shift_is_placed_at_dubai_hours(self):
        centre, _ = await self._centre("Asia/Dubai")
        start, end, _shift = await centre.find_next_available_slot(MONDAY_MIDNIGHT_UTC, 60)
        self.assertEqual((start, end), (datetime(2026, 6, 22, 4, 0), datetime(2026, 6, 22, 5, 0)),
                         "08:00 in Dubai is 04:00 UTC")

    async def test_bookings_and_deadlines_are_compared_as_instants(self):
        centre, _ = await self._centre("Asia/Dubai")
        booked = [[datetime(2026, 6, 22, 4, 0), datetime(2026, 6, 22, 6, 0)]]   # UTC, as stored
        with mock.patch.object(type(centre), "busy_bands", mock.AsyncMock(return_value=booked)):
            start, _end, _ = await centre.find_next_available_slot(MONDAY_MIDNIGHT_UTC, 60)
            self.assertEqual(start, datetime(2026, 6, 22, 6, 0), "the booked 04:00–06:00 UTC is skipped")
        start, end, _ = await centre.schedule_backward(datetime(2026, 6, 22, 23, 0), 60)
        self.assertEqual((start, end), (datetime(2026, 6, 22, 11, 0), datetime(2026, 6, 22, 12, 0)),
                         "the shift ends at 16:00 Dubai = 12:00 UTC")

    async def test_a_utc_schedule_is_unchanged(self):
        centre, _ = await self._centre("UTC")
        start, _end, _ = await centre.find_next_available_slot(MONDAY_MIDNIGHT_UTC, 60)
        self.assertEqual(start, datetime(2026, 6, 22, 8, 0))
