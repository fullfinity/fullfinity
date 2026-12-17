# SPDX-License-Identifier: Apache-2.0
"""The replenishment projection — the one answer to "is this short, when, and by how much".

Underscore-prefixed so model discovery skips it: plain arithmetic over events, no model.

Both the Replenishment screen (`ReplenishmentNeed.refresh`) and the scheduled reorder job
(`ReplenishmentRule._replenish`) take their numbers from `project`, so what the screen shows
and what the job orders cannot disagree. The stored "Needs Replenishment" flag they replaced
compared stock ON HAND with the minimum while the job ordered against the FORECAST, and the
two drifted in both directions.

The rule, in words a user can check against the row:

* **Horizon** — today plus the lead time: the furthest date an order placed now can still
  help with.
* **Position** — on hand, plus EVERY open supply (it is already ordered; ordering again
  because it lands late would buy twice), less the demand due by the horizon. Demand due
  later is not counted yet: a delivery in three months does not order stock today.
* A row needs ordering when the position is below the line — the rule's minimum, or zero
  for a product with no rule. The suggested quantity brings it back up to the rule's
  maximum (or to zero), rounded up to the order multiple.
* **Short On** — the first date the running total, taken in date order with each document
  on its own date, drops below the line. **Order By** is that date less the lead time.

An event with no date, or one already overdue, counts as today.
"""

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import List, Optional

from fullfinity.engine.utils import round_float


# Quantities below this are rounding noise, not stock.
_EPSILON = 1e-9


@dataclass
class Event:
    """One open document's effect on a product at a location."""

    day: Optional[date]
    quantity: float  # positive in, negative out, in the product's own unit
    document: str = ""  # its reference, as the user knows it ("WH/OUT/00042")
    partner_id: Optional[int] = None
    links: dict = field(default_factory=dict)  # {"transfer": id} / {"purchase_order": id} …


@dataclass
class Step:
    """An event placed on the timeline, with what stock looks like after it."""

    event: Event
    day: date
    projected: float
    counted: bool  # inside the horizon (always, for supply)
    crosses: bool  # the step at which stock first falls below the line


@dataclass
class Projection:
    on_hand: float
    incoming: float  # every open supply
    outgoing: float  # demand due by the horizon
    position: float  # on_hand + incoming - outgoing
    threshold: float
    horizon: date
    short_on: Optional[date]
    order_by: Optional[date]
    suggested: float
    needs_order: bool
    steps: List[Step]
    first_short: Optional[Event]  # the document at which stock first falls short
    demand_documents: int  # how many documents the counted demand comes from


def round_up(quantity, step):
    """`quantity` rounded UP to a whole number of `step`s (a suggestion below the need
    would not cover it). Settled to nine digits first: 4.08 / 0.001 is
    4080.0000000000005 in binary floats, and its ceiling would add a whole step."""
    if quantity <= 0:
        return 0.0
    if step and step > 0:
        return round_float(math.ceil(round_float(quantity / step, digits=9)) * step, digits=9)
    return quantity


def project(
    on_hand,
    events,
    *,
    today,
    lead_days=0,
    threshold=0.0,
    target=0.0,
    multiple=0.0,
    rounding=0.0,
):
    """Project one product at one location. See the module docstring for the rule."""
    horizon = today + timedelta(days=max(lead_days or 0, 0))

    def day_of(event):
        return max(event.day, today) if event.day else today

    incoming = sum(e.quantity for e in events if e.quantity > 0)
    outgoing = sum(-e.quantity for e in events if e.quantity < 0 and day_of(e) <= horizon)
    position = on_hand + incoming - outgoing
    needs_order = position < threshold - _EPSILON

    suggested = 0.0
    if needs_order:
        suggested = max(target, threshold) - position
        suggested = round_up(suggested, multiple) if multiple and multiple > 0 else suggested
        suggested = round_up(suggested, rounding) if rounding and rounding > 0 else suggested

    # The timeline: each document on its own date, supply before demand on the same day (a
    # receipt booked for the morning a delivery leaves is there for it).
    ordered = sorted(events, key=lambda e: (day_of(e), 0 if e.quantity > 0 else 1, e.document))
    running = on_hand
    short_on = today if on_hand < threshold - _EPSILON else None
    first_short = None
    steps = []
    for event in ordered:
        day = day_of(event)
        running += event.quantity
        crosses = short_on is None and running < threshold - _EPSILON
        if crosses:
            short_on = day
            first_short = event
        steps.append(
            Step(
                event=event,
                day=day,
                projected=running,
                counted=event.quantity > 0 or day <= horizon,
                crosses=crosses,
            )
        )

    order_by = short_on - timedelta(days=max(lead_days or 0, 0)) if short_on else None
    demand_documents = len(
        {
            e.document or id(e)
            for e in events
            if e.quantity < 0 and day_of(e) <= horizon
        }
    )
    return Projection(
        on_hand=on_hand,
        incoming=incoming,
        outgoing=outgoing,
        position=position,
        threshold=threshold,
        horizon=horizon,
        short_on=short_on,
        order_by=order_by,
        suggested=suggested,
        needs_order=needs_order,
        steps=steps,
        first_short=first_short,
        demand_documents=demand_documents,
    )
