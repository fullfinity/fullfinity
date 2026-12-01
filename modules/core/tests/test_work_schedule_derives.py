# SPDX-License-Identifier: Apache-2.0
"""A schedule line's hours from its shift, and a holiday's To Date from its From Date, hold
however the record is created — they were form effects, so a line or a holiday made through
the API or an import came out without them (and a holiday was refused for a To Date the form
would have filled in).

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_work_schedule_derives
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class WorkScheduleLineFromShiftTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.schedule = (await get_model("WorkSchedule").create(name="Derive Schedule"))[0]
        Shift = get_model("Shift")
        cls.night = (await Shift.create(
            name="Derive Night", default_start_time=22.0, default_end_time=6.0,
        ))[0]
        cls.day = (await Shift.create(
            name="Derive Day", default_start_time=8.0, default_end_time=16.0,
        ))[0]

    async def _line(self, **vals):
        Line = get_model("WorkScheduleLine")
        line = (await Line.create(schedule=self.schedule.id, day_of_week="Monday", **vals))[0]
        return await Line.filter(id=line.id).first()

    async def test_an_api_line_takes_the_shifts_hours(self):
        line = await self._line(shift=self.night.id)
        self.assertEqual(line.start_time, 22.0)
        self.assertEqual(line.end_time, 6.0)

    async def test_given_hours_stand(self):
        line = await self._line(shift=self.night.id, start_time=23.0)
        self.assertEqual(line.start_time, 23.0)
        self.assertEqual(line.end_time, 6.0, "what was not given is still derived")

    async def test_changing_the_shift_keeps_stated_hours(self):
        """The shift fills a block that states none; hours already there stand."""
        line = await self._line(shift=self.night.id)
        await line.update(shift=self.day.id)
        line = await get_model("WorkScheduleLine").filter(id=line.id).first()
        self.assertEqual((line.start_time, line.end_time), (22.0, 6.0))

    async def test_the_form_fills_an_empty_block(self):
        Line = get_model("WorkScheduleLine")
        on_form = await Line.new(
            {"schedule": self.schedule.id, "day_of_week": "Tuesday", "shift": self.day.id}, False
        )
        on_form, changed = await on_form.trigger_ui_effects("shift")
        self.assertEqual((on_form.start_time, on_form.end_time), (8.0, 16.0))
        self.assertIn("start_time", changed)
        self.assertIn("end_time", changed)


class WorkScheduleHolidayToDateTest(TestCase):

    async def _holiday(self, **vals):
        Holiday = get_model("WorkScheduleHoliday")
        holiday = (await Holiday.create(name="Derive Holiday", **vals))[0]
        return await Holiday.filter(id=holiday.id).first()

    async def test_an_api_holiday_with_one_date_is_that_day(self):
        holiday = await self._holiday(date_from=date(2026, 12, 25))
        self.assertEqual(holiday.date_to, date(2026, 12, 25))

    async def test_a_given_to_date_stands(self):
        holiday = await self._holiday(date_from=date(2026, 12, 24), date_to=date(2026, 12, 31))
        self.assertEqual(holiday.date_to, date(2026, 12, 31))
        await holiday.update(name="Shutdown")
        holiday = await get_model("WorkScheduleHoliday").filter(id=holiday.id).first()
        self.assertEqual(holiday.date_to, date(2026, 12, 31))

    async def test_the_form_fills_the_to_date(self):
        Holiday = get_model("WorkScheduleHoliday")
        on_form = await Holiday.new({"name": "Form Holiday", "date_from": date(2027, 1, 1)}, False)
        on_form, changed = await on_form.trigger_ui_effects("date_from")
        self.assertEqual(on_form.date_to, date(2027, 1, 1))
        self.assertIn("date_to", changed)
