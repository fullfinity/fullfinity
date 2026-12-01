# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Unit tests for deterministic Week/Month bucketing.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory_planning -k "test_bucketing"
"""

from datetime import date

from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.inventory_planning.models.bucketing import (
    MONTH,
    WEEK,
    add_months,
    bucket_index,
    build_buckets,
    build_forward_buckets,
    build_history_buckets,
)


class TestBucketing(TestCase):
    async def test_add_months_wraps_year_and_clamps_day(self):
        self.assertEqual(add_months(date(2025, 12, 15), 1), date(2026, 1, 15))
        self.assertEqual(add_months(date(2026, 1, 10), -1), date(2025, 12, 10))
        # Jan 31 + 1 month clamps to the last valid February day.
        self.assertEqual(add_months(date(2026, 1, 31), 1), date(2026, 2, 28))

    async def test_build_buckets_month(self):
        buckets = build_buckets(date(2026, 1, 10), 75, MONTH)
        # Covers Jan, Feb, Mar (Jan 10 + 75 days = late March).
        self.assertEqual(buckets[0], (date(2026, 1, 1), date(2026, 2, 1)))
        self.assertEqual(buckets[1], (date(2026, 2, 1), date(2026, 3, 1)))
        self.assertEqual(buckets[2][0], date(2026, 3, 1))
        # Half-open and contiguous: each end equals the next start.
        for (s1, e1), (s2, e2) in zip(buckets, buckets[1:]):
            self.assertEqual(e1, s2)

    async def test_build_buckets_week(self):
        buckets = build_buckets(date(2026, 1, 1), 21, WEEK)
        self.assertEqual(len(buckets), 3)
        self.assertEqual(buckets[0], (date(2026, 1, 1), date(2026, 1, 8)))
        self.assertEqual(buckets[2], (date(2026, 1, 15), date(2026, 1, 22)))

    async def test_history_buckets_exclude_current_period(self):
        # From mid-June, the 3 most recent *complete* months are Mar, Apr, May.
        buckets = build_history_buckets(date(2026, 6, 19), 3, MONTH)
        self.assertEqual(len(buckets), 3)
        self.assertEqual(buckets[0][0], date(2026, 3, 1))
        self.assertEqual(buckets[-1], (date(2026, 5, 1), date(2026, 6, 1)))
        # The current (partial) month is never included.
        self.assertTrue(all(end <= date(2026, 6, 1) for _, end in buckets))

    async def test_forward_buckets(self):
        buckets = build_forward_buckets(date(2026, 6, 1), 2, MONTH)
        self.assertEqual(
            buckets,
            [
                (date(2026, 6, 1), date(2026, 7, 1)),
                (date(2026, 7, 1), date(2026, 8, 1)),
            ],
        )

    async def test_bucket_index(self):
        buckets = build_buckets(date(2026, 1, 1), 60, MONTH)
        self.assertEqual(bucket_index(date(2026, 1, 15), buckets), 0)
        self.assertEqual(bucket_index(date(2026, 2, 1), buckets), 1)
        self.assertIsNone(bucket_index(date(2025, 12, 31), buckets))
        self.assertIsNone(bucket_index(date(2027, 1, 1), buckets))
