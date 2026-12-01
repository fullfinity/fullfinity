# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Placing a task on the working days the person it is assigned to actually has free.

Project tasks are planned in whole days, so this works in days — but the question
underneath ("is this a working day for them, and are they already busy?") is the same
one the shop floor asks about a work centre, and it has the same answer: the assignee's
`WorkSchedule`, its lines, and the holidays that apply to it. Nothing about weekends or
opening hours is re-decided here; the schedule is asked.

A task with no assignee, or an assignee with no work schedule, has no calendar to
consult. Rather than inventing one, that falls back to Monday-Friday — the same default
the Gantt's own non-working shading draws when a view declares no method, so a re-plan
never disagrees with the greyed-out columns the planner is looking at.
"""

from datetime import timedelta

# How far ahead a placement will look before giving up and stacking the task at the
# earliest legal day anyway. Two years of working days is far past the point where a
# plan means anything; the board showing an overload beats a silent infinite walk.
MAX_SEARCH_DAYS = 730

_FALLBACK_DAILY_MINUTES = 8 * 60


async def working_calendar(user):
    """The assignee's schedule as ``(schedule, lines, holidays)``, or None.

    None means "no calendar declared" and every reader below falls back to Mon-Fri.
    """
    if user is None:
        return None
    await user.fetch_related("work_schedule")
    schedule = user.work_schedule
    if not schedule:
        return None
    await schedule.fetch_related("lines")
    lines = schedule.lines or []
    for line in lines:
        # What get_available_intervals_on_date reads the capacity factor off, and the
        # shape WorkCenter hands it too — the schedule engine is shared, so the way its
        # lines are prepared has to be as well.
        await line.fetch_related("shift")
        line._shift_obj = line.shift
    holidays = await schedule.get_applicable_holidays()
    return (schedule, lines, holidays)


def is_working_day(calendar, day):
    """Whether `day` is one the assignee works — their schedule's answer, or Mon-Fri."""
    if calendar is None:
        return day.isoweekday() <= 5
    schedule, lines, holidays = calendar
    return schedule.get_available_minutes_on_date(lines, day, holidays=holidays) > 0


def daily_minutes(calendar, day):
    """Minutes the assignee works on `day` (0 when they don't)."""
    if calendar is None:
        return _FALLBACK_DAILY_MINUTES if day.isoweekday() <= 5 else 0
    schedule, lines, holidays = calendar
    return schedule.get_available_minutes_on_date(lines, day, holidays=holidays)


def working_days_between(calendar, start, end):
    """How many working days the inclusive span [start, end] covers — a task's length
    in the only unit that survives being moved across a weekend."""
    if not start or not end or end < start:
        return 0
    count, day = 0, start
    while day <= end:
        if is_working_day(calendar, day):
            count += 1
        day += timedelta(days=1)
    return count


def working_days_for_hours(calendar, hours, from_day):
    """Working days needed to absorb `hours` of effort, counted on the assignee's own
    day lengths from `from_day` — a 6-hour day and an 8-hour day are not the same day.
    """
    remaining = (hours or 0) * 60.0
    if remaining <= 0:
        return 0
    days, day, searched = 0, from_day, 0
    while remaining > 0 and searched < MAX_SEARCH_DAYS:
        minutes = daily_minutes(calendar, day)
        if minutes > 0:
            remaining -= minutes
            days += 1
        day += timedelta(days=1)
        searched += 1
    return max(days, 1)


def place(calendar, occupied, earliest, needed_days):
    """The first `needed_days` working days at or after `earliest` that the assignee
    has not already spent on something else.

    Returns ``(start, end, days)`` — `days` being the actual dates taken, so the caller
    can mark them occupied before placing the next task. A task planned in whole days
    owns the days it spans: two tasks for one person do not share a day, which is what
    makes this a capacity answer rather than a calendar one.
    """
    needed_days = max(1, needed_days)
    taken, day, searched = [], earliest, 0
    while len(taken) < needed_days and searched < MAX_SEARCH_DAYS:
        if is_working_day(calendar, day) and day not in occupied:
            taken.append(day)
        day += timedelta(days=1)
        searched += 1
    if not taken:
        # Nothing free within the horizon: place it at the earliest legal day and let
        # the board show the overload, rather than refusing the planner's drag.
        return (earliest, earliest + timedelta(days=needed_days - 1), [earliest])
    return (taken[0], taken[-1], taken)


def span_days(start, end):
    """Every calendar date in the inclusive span, for marking a person's time spent."""
    if not start or not end or end < start:
        return []
    out, day = [], start
    while day <= end:
        out.append(day)
        day += timedelta(days=1)
    return out
