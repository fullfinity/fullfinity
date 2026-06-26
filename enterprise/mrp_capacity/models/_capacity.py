"""Shared capacity math for the load board and the rough-cut check.

Plain helpers (not a model) — imported relatively by the capacity models. Uses a
datetime half-open range to bucket scheduled work orders (the ORM has no
``__date`` lookup)."""

from datetime import datetime, time, timedelta

from fullfinity.engine.base import get_model

_EXCLUDED_WO_STATES = ["Done", "Cancelled"]


async def gross_minutes(wc, target_date):
    """Gross available minutes on a date from the work schedule, or the fallback
    working hours when no schedule is assigned. Does not subtract scheduled work."""
    lines = await wc._get_schedule_lines()
    if lines is not None:
        return wc.schedule.get_available_minutes_on_date(lines, target_date)
    return (wc.hours_per_day or 8.0) * 60


async def gross_minutes_range(wc, start, end):
    """Gross available minutes summed over [start, end) — schedule fetched once."""
    lines = await wc._get_schedule_lines()
    total = 0.0
    d = start
    while d < end:
        if lines is not None:
            total += wc.schedule.get_available_minutes_on_date(lines, d)
        else:
            total += (wc.hours_per_day or 8.0) * 60
        d += timedelta(days=1)
    return total


async def scheduled_minutes(wc, target_date):
    """Minutes consumed by open work orders scheduled to start on a date."""
    return await scheduled_minutes_range(wc, target_date, target_date + timedelta(days=1))


async def scheduled_minutes_range(wc, start, end):
    """Minutes consumed by open work orders scheduled to start within [start, end)
    — a single query for the whole range."""
    WorkOrder = get_model("WorkOrder")
    wos = await WorkOrder.filter(
        work_center=wc.id,
        scheduled_start__gte=datetime.combine(start, time.min),
        scheduled_start__lt=datetime.combine(end, time.min),
        state__nin=_EXCLUDED_WO_STATES,
    ).all()
    return sum((w.expected_duration or 0) for w in wos)


async def available_minutes(wc, target_date):
    """Remaining capacity on a date = gross minus already-scheduled."""
    return max(0, await gross_minutes(wc, target_date) - await scheduled_minutes(wc, target_date))
