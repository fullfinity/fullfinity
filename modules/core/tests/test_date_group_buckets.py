# SPDX-License-Identifier: Apache-2.0
"""A date grouping's bucket label IS its bucket.

Grouping a list by a period has two implementations that must agree: the aggregate
path truncates in SQL and labels the resulting `<field>_<interval>` column, while the
default (List/Kanban) path reads the raw column and groups rows by this label. So the
label is not cosmetic — two rows land in the same group exactly when it renders them
the same string.

That is why an unhandled interval is worse than an error: it falls through to the raw
timestamp, and every row becomes its own group. `week` and `quarter` did exactly that
on the default path while working on the aggregate one, so the same grouping behaved
differently depending on whether a measure had been asked for.
"""

from datetime import datetime

from fullfinity.engine.testing import TestCase
from fullfinity.engine.api.api import format_date_bucket


class TestDateGroupBuckets(TestCase):
    async def test_every_offered_interval_buckets(self):
        # Two moments inside one period must share a label, and a moment outside it
        # must not — for every period the UI offers.
        cases = [
            ("day", datetime(2026, 3, 4, 1, 15), datetime(2026, 3, 4, 23, 59), datetime(2026, 3, 5, 0, 1)),
            ("week", datetime(2026, 3, 2), datetime(2026, 3, 8, 23, 59), datetime(2026, 3, 9)),
            ("month", datetime(2026, 3, 1), datetime(2026, 3, 31, 23, 59), datetime(2026, 4, 1)),
            ("quarter", datetime(2026, 1, 1), datetime(2026, 3, 31), datetime(2026, 4, 1)),
            ("year", datetime(2026, 1, 1), datetime(2026, 12, 31), datetime(2027, 1, 1)),
        ]
        for interval, inside_a, inside_b, outside in cases:
            self.assertEqual(
                format_date_bucket(inside_a, interval),
                format_date_bucket(inside_b, interval),
                f"{interval}: two moments in one period must group together",
            )
            self.assertNotEqual(
                format_date_bucket(inside_a, interval),
                format_date_bucket(outside, interval),
                f"{interval}: a moment outside the period must group apart",
            )

    async def test_week_and_quarter_carry_their_year(self):
        # Without the year, the same week or quarter of two different years collapses
        # into one bucket.
        self.assertNotEqual(
            format_date_bucket(datetime(2026, 3, 2), "week"),
            format_date_bucket(datetime(2025, 3, 3), "week"),
        )
        self.assertNotEqual(
            format_date_bucket(datetime(2026, 2, 1), "quarter"),
            format_date_bucket(datetime(2025, 2, 1), "quarter"),
        )
        self.assertEqual(format_date_bucket(datetime(2026, 2, 1), "quarter"), "Q1 2026")
        self.assertEqual(format_date_bucket(datetime(2026, 11, 1), "quarter"), "Q4 2026")

    async def test_unknown_interval_falls_back_to_the_raw_value(self):
        # Not a bucket — it is the escape hatch for a plain datetime column that only
        # LOOKS like a truncation alias. It must stay lossless.
        moment = datetime(2026, 3, 4, 9, 30)
        self.assertEqual(format_date_bucket(moment, "fortnight"), moment.isoformat())
        self.assertEqual(format_date_bucket(moment, ""), moment.isoformat())
