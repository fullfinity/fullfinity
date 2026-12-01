# SPDX-License-Identifier: Apache-2.0
"""Calendar-aware cadence math for preventive maintenance plans.

Deliberately re-implements the interval arithmetic rather than importing it — a
free module must not depend on an enterprise module (the recurring-billing plans
that use the same approach live behind the license gate). Kept tiny and pure so
it needs no ORM context.
"""

from dateutil.relativedelta import relativedelta

_UNIT_DELTA = {
    "Day": lambda n: relativedelta(days=n),
    "Week": lambda n: relativedelta(weeks=n),
    "Month": lambda n: relativedelta(months=n),
    "Year": lambda n: relativedelta(years=n),
}


def next_date(from_date, count, unit):
    """Return ``from_date`` advanced by ``count`` x ``unit`` (calendar-aware, so
    month/year steps land on the right day-of-month)."""
    n = max(1, int(count or 1))
    make = _UNIT_DELTA.get(unit or "Month", _UNIT_DELTA["Month"])
    return from_date + make(n)


def meter_due_at(last_service, interval):
    """The meter reading at which a unit's next usage-based service falls due — its baseline
    plus the plan's interval — or None when the plan has no positive interval. The one answer
    to "due at what reading?": the sweep raises a request when the meter reaches it, and the
    line shows it, so the two cannot disagree."""
    if not interval or interval <= 0:
        return None
    return (last_service or 0.0) + interval
