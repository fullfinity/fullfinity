# SPDX-License-Identifier: Apache-2.0
"""
Work Schedule Holiday Tests

Holidays/closures override the recurring weekly WorkSchedule pattern and are
subtracted from the available intervals — so every scheduling consumer (work
centers, MRP finite-capacity scheduling) honours them. Tests cover:
- baseline unchanged when there are no holidays
- full-day closure removes the whole day
- half-day closure trims/splits intervals
- multi-day shutdown
- company-wide (schedule-less) holidays via get_applicable_holidays
- forward / backward scheduling skipping closed days
- validation rules
"""

from datetime import date, datetime
from types import SimpleNamespace

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


# A known Monday and the following Tuesday (June 2026: the 22nd is a Monday).
MON = date(2026, 6, 22)
TUE = date(2026, 6, 23)


def _line(day_of_week, start_time, end_time):
    """A lightweight WorkScheduleLine stand-in for interval math.

    get_available_intervals_on_date only reads day_of_week / start_time /
    end_time / _shift_obj, so a stand-in keeps the holiday-subtraction tests
    independent of WorkScheduleLine persistence.
    """
    return SimpleNamespace(
        day_of_week=day_of_week,
        start_time=start_time,
        end_time=end_time,
        _shift_obj=None,
    )


class WorkScheduleHolidayBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        WorkSchedule = get_model("WorkSchedule")
        Company = get_model("Company")
        cls.company = await Company.filter().first()
        cls.schedule = await WorkSchedule.create(
            name="Test 8-16 Mon-Fri",
            company=cls.company,
        )
        # Mon..Fri 08:00-16:00
        cls.lines = [
            _line(dow, 8.0, 16.0)
            for dow in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
        ]

    async def _holiday(self, **vals):
        Holiday = get_model("WorkScheduleHoliday")
        vals.setdefault("schedule", self.schedule)
        vals.setdefault("date_to", vals.get("date_from"))
        return await Holiday.create(**vals)


class TestIntervalSubtraction(WorkScheduleHolidayBase):
    async def test_baseline_no_holidays(self):
        """With no holidays the weekly pattern is unchanged: 8h = 480 min."""
        minutes = self.schedule.get_available_minutes_on_date(self.lines, MON)
        self.assertEqual(minutes, 480.0)
        intervals = self.schedule.get_available_intervals_on_date(self.lines, MON)
        self.assertEqual(len(intervals), 1)

    async def test_full_day_closure_removes_day(self):
        """A full-day holiday yields zero available time and no intervals."""
        h = await self._holiday(name="Closed Monday", date_from=MON)
        minutes = self.schedule.get_available_minutes_on_date(self.lines, MON, holidays=[h])
        self.assertEqual(minutes, 0.0)
        intervals = self.schedule.get_available_intervals_on_date(self.lines, MON, holidays=[h])
        self.assertEqual(intervals, [])
        # A different day is unaffected.
        self.assertEqual(
            self.schedule.get_available_minutes_on_date(self.lines, TUE, holidays=[h]),
            480.0,
        )

    async def test_half_day_closure_splits_interval(self):
        """A 12:00-13:00 closure trims the 8-16 interval into 8-12 and 13-16."""
        h = await self._holiday(
            name="Lunch closure", date_from=MON, start_time=12.0, end_time=13.0
        )
        minutes = self.schedule.get_available_minutes_on_date(self.lines, MON, holidays=[h])
        self.assertEqual(minutes, 420.0)  # 480 - 60
        intervals = self.schedule.get_available_intervals_on_date(self.lines, MON, holidays=[h])
        self.assertEqual(len(intervals), 2)
        (s1, e1, *_), (s2, e2, *_) = intervals
        self.assertEqual((s1.hour, e1.hour), (8, 12))
        self.assertEqual((s2.hour, e2.hour), (13, 16))

    async def test_half_day_closure_trims_edge(self):
        """A closure overlapping only the start trims, doesn't split."""
        h = await self._holiday(
            name="Late open", date_from=MON, start_time=6.0, end_time=10.0
        )
        intervals = self.schedule.get_available_intervals_on_date(self.lines, MON, holidays=[h])
        self.assertEqual(len(intervals), 1)
        s, e, *_ = intervals[0]
        self.assertEqual((s.hour, e.hour), (10, 16))

    async def test_multi_day_shutdown(self):
        """A date_from..date_to range closes every day in the span."""
        h = await self._holiday(name="Shutdown", date_from=MON, date_to=TUE)
        self.assertEqual(self.schedule.get_available_minutes_on_date(self.lines, MON, holidays=[h]), 0.0)
        self.assertEqual(self.schedule.get_available_minutes_on_date(self.lines, TUE, holidays=[h]), 0.0)

    async def test_inactive_holiday_ignored(self):
        h = await self._holiday(name="Cancelled", date_from=MON, active=False)
        self.assertEqual(
            self.schedule.get_available_minutes_on_date(self.lines, MON, holidays=[h]),
            480.0,
        )


class TestForwardBackwardScheduling(WorkScheduleHolidayBase):
    async def test_forward_skips_closed_day(self):
        """find_next_available_slot jumps past a full-day closure to the next open day."""
        h = await self._holiday(name="Closed Monday", date_from=MON)
        after = datetime(MON.year, MON.month, MON.day, 8, 0)
        slot = self.schedule.find_next_available_slot(
            self.lines, after, 60, holidays=[h]
        )
        self.assertIsNotNone(slot)
        start, end, _shift = slot
        self.assertEqual(start.date(), TUE)
        self.assertEqual(start.hour, 8)

    async def test_forward_without_holiday_uses_same_day(self):
        after = datetime(MON.year, MON.month, MON.day, 8, 0)
        slot = self.schedule.find_next_available_slot(self.lines, after, 60)
        start, _end, _shift = slot
        self.assertEqual(start.date(), MON)

    async def test_backward_skips_closed_day(self):
        """schedule_backward skips a closed Tuesday back to Monday."""
        h = await self._holiday(name="Closed Tuesday", date_from=TUE)
        deadline = datetime(TUE.year, TUE.month, TUE.day, 16, 0)
        slot = self.schedule.schedule_backward(self.lines, deadline, 60, holidays=[h])
        self.assertIsNotNone(slot)
        start, end, _shift = slot
        self.assertEqual(end.date(), MON)


class TestApplicableHolidays(WorkScheduleHolidayBase):
    async def test_schedule_specific_holiday_fetched(self):
        await self._holiday(name="Own holiday", date_from=MON)
        holidays = await self.schedule.get_applicable_holidays()
        self.assertTrue(any(h.name == "Own holiday" for h in holidays))

    async def test_company_wide_holiday_applies(self):
        """A holiday with no schedule but matching company applies to the schedule."""
        Holiday = get_model("WorkScheduleHoliday")
        await Holiday.create(
            name="Public Holiday",
            schedule=None,
            company=self.company,
            date_from=MON,
            date_to=MON,
        )
        holidays = await self.schedule.get_applicable_holidays(company=self.company)
        self.assertTrue(any(h.name == "Public Holiday" for h in holidays))


class TestValidation(WorkScheduleHolidayBase):
    async def test_end_before_start_date_rejected(self):
        with self.assertRaises(UserError):
            await self._holiday(name="Bad range", date_from=TUE, date_to=MON)

    async def test_start_time_without_end_rejected(self):
        with self.assertRaises(UserError):
            await self._holiday(name="Half open", date_from=MON, start_time=12.0)

    async def test_end_time_not_after_start_rejected(self):
        with self.assertRaises(UserError):
            await self._holiday(
                name="Inverted", date_from=MON, start_time=14.0, end_time=10.0
            )


class TestNonworkingBands(TestCase):
    """The shared resource-availability primitive — WorkSchedule.nonworking_bands — and
    the core User.calendar_nonworking that consumes it. (hr layers approved leaves on
    top via __inherit__; covered in the hr suite.)"""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()
        WorkSchedule = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        Company = get_model("Company")
        company = await Company.filter().first()
        cls.schedule = await WorkSchedule.create(name="NW 8-16 Mon-Fri", company=company)
        for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"):
            await WSL.create(schedule=cls.schedule.id, day_of_week=day, start_time=8.0, end_time=16.0)

    async def test_nonworking_bands_are_the_off_hours_complement(self):
        """A single working Monday (08:00–16:00) → the two off-hours bands around it."""
        bands = await self.schedule.nonworking_bands(MON, TUE)
        self.assertEqual(
            bands,
            [
                [datetime(2026, 6, 22, 0, 0), datetime(2026, 6, 22, 8, 0)],
                [datetime(2026, 6, 22, 16, 0), datetime(2026, 6, 23, 0, 0)],
            ],
        )

    async def test_user_calendar_nonworking_uses_work_schedule(self):
        """User.calendar_nonworking serializes the user's schedule off-hours — the core
        path, no hr required."""
        User = get_model("User")
        await self.admin.update(work_schedule=self.schedule.id)
        self.act_as(self.admin)
        result = await User.calendar_nonworking(date_from=MON.isoformat(), date_to=TUE.isoformat())
        self.assertEqual(
            result,
            [
                ["2026-06-22T00:00:00", "2026-06-22T08:00:00"],
                ["2026-06-22T16:00:00", "2026-06-23T00:00:00"],
            ],
        )

    async def test_user_calendar_nonworking_without_schedule_is_empty(self):
        """No work schedule → no shading (and never a 500), so any calendar — e.g. the
        meetings calendar without hr — degrades cleanly instead of crashing."""
        User = get_model("User")
        await self.admin.update(work_schedule=None)
        self.act_as(self.admin)
        result = await User.calendar_nonworking(date_from=MON.isoformat(), date_to=TUE.isoformat())
        self.assertEqual(result, [])
