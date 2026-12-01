# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Deterministic Week / Month bucketing for the planning horizon and history.

Pure date arithmetic (stdlib only) so the bucketing — which underpins both the
forecast history aggregation and the time-phased plan — can be unit-tested in
isolation and is guaranteed reproducible (a run with no data changes produces
identical buckets).
"""

import calendar
from datetime import date, timedelta

WEEK = "Week"
MONTH = "Month"


def add_months(d, n):
    """Shift `d` by `n` calendar months, clamping the day to the month length."""
    month_index = d.month - 1 + n
    year = d.year + month_index // 12
    month = month_index % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def bucket_start(d, bucket, anchor):
    """Return the start date of the bucket that contains `d`.

    Month buckets align to the first of the month; Week buckets align to 7-day
    windows measured from `anchor` (so the plan and its history share a grid).
    """
    if bucket == MONTH:
        return d.replace(day=1)
    delta = (d - anchor).days
    return anchor + timedelta(days=(delta // 7) * 7)


def build_buckets(start, horizon_days, bucket):
    """Forward buckets covering ``[start, start + horizon_days)``.

    Returns a list of ``(period_start, period_end)`` half-open intervals, in
    chronological order.
    """
    buckets = []
    end_limit = start + timedelta(days=max(0, int(horizon_days)))
    if bucket == MONTH:
        cur = start.replace(day=1)
        while cur < end_limit:
            nxt = add_months(cur, 1).replace(day=1)
            buckets.append((cur, nxt))
            cur = nxt
    else:
        cur = start
        while cur < end_limit:
            nxt = cur + timedelta(days=7)
            buckets.append((cur, nxt))
            cur = nxt
    return buckets


def build_forward_buckets(start, n_periods, bucket):
    """`n_periods` forward buckets starting at `start` (oldest -> newest)."""
    n = max(0, int(n_periods))
    buckets = []
    cur = start.replace(day=1) if bucket == MONTH else start
    for _ in range(n):
        nxt = add_months(cur, 1).replace(day=1) if bucket == MONTH else cur + timedelta(days=7)
        buckets.append((cur, nxt))
        cur = nxt
    return buckets


def build_history_buckets(end, n_periods, bucket):
    """The `n_periods` most recent *complete* buckets before `end`.

    Excludes the partial current period (a half-finished month/week would
    understate demand and poison the forecast). Returns oldest -> newest.
    """
    n = max(0, int(n_periods))
    if bucket == MONTH:
        # Newest complete bucket is the month before the month containing `end`.
        current_month_start = end.replace(day=1)
        start = add_months(current_month_start, -n).replace(day=1)
        return build_forward_buckets(start, n, MONTH)
    # Weeks: n complete 7-day windows immediately preceding `end`.
    start = end - timedelta(days=7 * n)
    return build_forward_buckets(start, n, WEEK)


def bucket_index(d, buckets):
    """Index of the bucket containing date `d`, or None if outside all buckets."""
    for i, (start, end) in enumerate(buckets):
        if start <= d < end:
            return i
    return None
