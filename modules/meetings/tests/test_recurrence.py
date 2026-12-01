# SPDX-License-Identifier: Apache-2.0
"""
Tests for meeting recurrence.

A recurring master meeting generates concrete occurrence Meetings (linked via
recurrence_parent), bounded by a count or an end date.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module meetings -k test_recurrence
"""

from datetime import datetime, timedelta, timezone, date

from dateutil.parser import isoparse

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError


def _as_dt(value):
    return isoparse(value) if isinstance(value, str) else value


class TestMeetingRecurrence(TestCase):
    async def _master(self, **kwargs):
        Meeting = get_model("Meeting")
        start = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
        defaults = dict(
            name="Recurring Meeting",
            start_time=start,
            end_time=start + timedelta(hours=1),
        )
        defaults.update(kwargs)
        return await Meeting.create(**defaults)

    async def test_weekly_count_generates_occurrences(self):
        Meeting = get_model("Meeting")
        master = await self._master(recurrence="Weekly", recurrence_interval=1, recurrence_count=4)

        await master.action_generate_recurrences()

        occurrences = await Meeting.filter(recurrence_parent=master.id).order_by("start_time ASC").all()
        self.assertEqual(len(occurrences), 3)  # master is #1, so 3 children → 4 total

        first = occurrences[0]
        self.assertEqual(_as_dt(first.start_time).date(), date(2026, 7, 8))  # +1 week
        self.assertEqual(_as_dt(first.end_time) - _as_dt(first.start_time), timedelta(hours=1))
        # Occurrences are concrete, not recurring themselves.
        self.assertEqual(first.recurrence, "None")

    async def test_end_date_bounds_occurrences(self):
        Meeting = get_model("Meeting")
        master = await self._master(
            recurrence="Weekly",
            recurrence_interval=1,
            recurrence_end=date(2026, 7, 15),
        )
        await master.action_generate_recurrences()
        # Master Jul 1; weekly → Jul 8, Jul 15 (== end, kept), Jul 22 (> end, stop).
        occurrences = await Meeting.filter(recurrence_parent=master.id).all()
        self.assertEqual(len(occurrences), 2)

    async def test_regenerate_is_idempotent(self):
        Meeting = get_model("Meeting")
        master = await self._master(recurrence="Daily", recurrence_count=5)
        await master.action_generate_recurrences()
        await master.action_generate_recurrences()  # regenerate, not duplicate
        occurrences = await Meeting.filter(recurrence_parent=master.id).all()
        self.assertEqual(len(occurrences), 4)

    async def test_monthly_interval(self):
        Meeting = get_model("Meeting")
        master = await self._master(recurrence="Monthly", recurrence_interval=2, recurrence_count=3)
        await master.action_generate_recurrences()
        occurrences = await Meeting.filter(recurrence_parent=master.id).order_by("start_time ASC").all()
        self.assertEqual(len(occurrences), 2)
        # Every 2 months from Jul 1 → Sep 1, Nov 1.
        self.assertEqual(_as_dt(occurrences[0].start_time).date(), date(2026, 9, 1))
        self.assertEqual(_as_dt(occurrences[1].start_time).date(), date(2026, 11, 1))

    async def test_non_recurring_generate_raises(self):
        m = await self._master()  # recurrence defaults to "None"
        with self.assertRaises(UserError):
            await m.action_generate_recurrences()

    async def test_generic_constraint_enforced_on_update(self):
        """A non-tree @Model.validate constraint (`validate_recurrence`) is now
        enforced on the update() chokepoint, on all three update paths — not just
        on create()/save(). It previously passed silently on a direct update()."""
        Meeting = get_model("Meeting")
        master = await self._master(recurrence="Weekly", recurrence_interval=1)

        # A satisfying update still succeeds.
        await master.update(recurrence_interval=2)
        self.assertEqual((await Meeting.filter(id=master.id).first()).recurrence_interval, 2)

        # Interval < 1 while recurring violates the constraint — every path rejects.
        # 1) instance update()
        with self.assertRaises(ValidationError):
            await master.update(recurrence_interval=0)
        # 2) bulk classmethod update([...])
        fresh = await Meeting.filter(id=master.id).first()
        with self.assertRaises(ValidationError):
            await Meeting.update([fresh], recurrence_interval=0)
        # 3) QuerySet.update()
        with self.assertRaises(ValidationError):
            await Meeting.filter(id=master.id).update(recurrence_interval=0)

        # Rejected before writing — the interval is still the last valid value.
        self.assertEqual((await Meeting.filter(id=master.id).first()).recurrence_interval, 2)

    async def test_occurrences_keep_the_series_reminder(self):
        """A weekly standup reminded 10 minutes ahead is reminded every week — occurrences
        were generated with no reminder, so only the first meeting ever sent one."""
        Meeting = get_model("Meeting")
        master = await self._master(recurrence="Weekly", recurrence_interval=1, recurrence_count=3,
                                    reminder_minutes=10)
        await master.action_generate_recurrences()
        occurrences = await Meeting.filter(recurrence_parent=master.id).all()
        self.assertEqual(len(occurrences), 2)
        self.assertTrue(all(o.reminder_minutes == 10 for o in occurrences))
