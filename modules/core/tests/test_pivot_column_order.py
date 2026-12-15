# SPDX-License-Identifier: Apache-2.0
"""A pivot's columns are ordered by their own grouped values, not by where they first appear.

The grouped rows are sorted rows-first (the row grouping, then the column grouping), and the
pivot used to take its columns in the order they first showed up while reading those rows. So a
day or week that occurred only under a later row landed at the end: a pivot of pages by week
read W48, W49, W50, W47.

Also pins the week label's year: a week is labelled with its ISO week year, so the week that
starts Mon 30 Dec 2024 is "W01 2025" and is not merged with the real first week of 2024.
"""

from datetime import datetime

from fullfinity.engine.api.api import fetch_model_data, format_date_bucket
from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import get_registry
from fullfinity.engine.testing import TestCase


class TestPivotColumnOrder(TestCase):
    async def _pivot(self, interval):
        Announcement = get_model("Announcement")
        # Row "Alpha" sees 3 and 5 Dec; only the later row "Beta" sees 1 Dec — rows-first
        # reading meets 3 Dec, then 5 Dec, then 1 Dec.
        await Announcement.create([
            {"uid": "pco-1", "message": "Pco Alpha", "starts_at": datetime(2026, 12, 3, 12)},
            {"uid": "pco-2", "message": "Pco Alpha", "starts_at": datetime(2026, 12, 5, 12)},
            {"uid": "pco-3", "message": "Pco Beta", "starts_at": datetime(2026, 12, 1, 12)},
            {"uid": "pco-4", "message": "Pco Beta", "starts_at": None},
            {"uid": "pco-5", "message": "Pco Beta", "starts_at": datetime(2026, 11, 20, 12)},
        ])
        tree, _ = await fetch_model_data(
            "Announcement",
            filter_str="Q(uid__startswith='pco-')",
            group_fields=[{"field": "message"}, {"field": "starts_at", "interval": interval}],
            measure="Count",
            mode="pivot",
            model_registry=get_registry("Announcement"),
            row_field_count=1,
        )
        return tree

    async def test_day_columns_follow_the_calendar_not_the_rows(self):
        tree = await self._pivot("day")
        self.assertEqual(
            [c["label"] for c in tree["columns"]],
            ["20 Nov 2026", "01 Dec 2026", "03 Dec 2026", "05 Dec 2026", "(blank)"],
        )

    async def test_week_columns_follow_the_calendar_not_the_rows(self):
        tree = await self._pivot("week")
        self.assertEqual(
            [c["label"] for c in tree["columns"]],
            ["W47 2026", "W49 2026", "(blank)"],
        )

    async def test_rows_keep_their_own_order(self):
        tree = await self._pivot("day")
        self.assertEqual([r["key"] for r in tree["rows"]], ["Pco Alpha", "Pco Beta"])


class TestWeekLabelUsesIsoYear(TestCase):
    async def test_year_end_week_is_labelled_with_its_iso_year(self):
        self.assertEqual(format_date_bucket(datetime(2024, 12, 30), "week"), "W01 2025")
        self.assertEqual(format_date_bucket(datetime(2024, 1, 1), "week"), "W01 2024")
        self.assertEqual(format_date_bucket(datetime(2026, 12, 28), "week"), "W53 2026")
