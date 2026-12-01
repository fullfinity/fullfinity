# SPDX-License-Identifier: Apache-2.0
"""A work schedule's working time between two moments (`WorkSchedule.working_calendar`).

Anything charged or counted by working day — a rental that charges only working days, a
payslip's working days — asks this one question, so a partial day, a weekend and a holiday
must each count the same everywhere.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_working_calendar
"""
from datetime import date, datetime

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class WorkingCalendarTest(TestCase):
    async def setUp(self):
        Schedule = get_model("WorkSchedule")
        Line = get_model("WorkScheduleLine")
        self.schedule = (await Schedule.create(name="Calendar Test Week", timezone="UTC"))[0]
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await Line.create(schedule=self.schedule.id, day_of_week=day, start_time=8.0, end_time=17.0)

    async def _calendar(self):
        schedule = await get_model("WorkSchedule").filter(id=self.schedule.id).first()
        return await schedule.working_calendar()

    async def test_a_whole_week_is_five_working_days(self):
        calendar = await self._calendar()
        # Monday 2 March 2026 to the next Monday.
        self.assertEqual(calendar.days_between(datetime(2026, 3, 2), datetime(2026, 3, 9)), 5.0)
        self.assertEqual(calendar.count_days(date(2026, 3, 2), date(2026, 3, 8)), 5)

    async def test_part_of_a_working_day_counts_its_share(self):
        calendar = await self._calendar()
        # Friday 12:30 to Monday 12:30: half of Friday's hours and half of Monday's.
        self.assertAlmostEqual(
            calendar.days_between(datetime(2026, 3, 6, 12, 30), datetime(2026, 3, 9, 12, 30)), 1.0)

    async def test_a_weekend_costs_nothing(self):
        calendar = await self._calendar()
        self.assertEqual(calendar.days_between(datetime(2026, 3, 7), datetime(2026, 3, 9)), 0.0)

    async def test_a_holiday_is_not_a_working_day(self):
        await get_model("WorkScheduleHoliday").create(
            name="Calendar Test Holiday", schedule=self.schedule.id,
            date_from=date(2026, 3, 4), date_to=date(2026, 3, 4),
        )
        calendar = await self._calendar()
        self.assertEqual(calendar.days_between(datetime(2026, 3, 2), datetime(2026, 3, 9)), 4.0)
        self.assertFalse(calendar.is_working_day(date(2026, 3, 4)))
