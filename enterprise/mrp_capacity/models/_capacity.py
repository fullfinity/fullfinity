# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Capacity readings for the load board and the rough-cut check.

Deliberately thin: "how loaded is this work centre" has ONE answer, and it lives on
the work centre itself (`WorkCenter.available_minutes_range`) because the forward and
backward schedulers need the same numbers to place work. A second copy here is how the
board came to report a fully-booked pair of machines at 200% — it summed operations
against a single machine's calendar, because `capacity` was a field nothing read."""

from datetime import timedelta


async def load_over(wc, start, end):
    """Gross, booked and free minutes for `wc` over the half-open date range."""
    return await wc.available_minutes_range(start, end)


async def available_minutes(wc, target_date):
    """Remaining capacity on a date."""
    return await wc.get_available_minutes_on_date(target_date)


async def gross_minutes_range(wc, start, end):
    """Gross capacity over [start, end) — the calendar times the number of units."""
    return (await load_over(wc, start, end))["gross"]


async def scheduled_minutes_range(wc, start, end):
    """Minutes of that range already committed to work orders."""
    return (await load_over(wc, start, end))["booked"]


async def gross_minutes(wc, target_date):
    """Gross capacity on a single date."""
    return await gross_minutes_range(wc, target_date, target_date + timedelta(days=1))


async def scheduled_minutes(wc, target_date):
    """Committed minutes on a single date."""
    return await scheduled_minutes_range(wc, target_date, target_date + timedelta(days=1))
