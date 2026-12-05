# SPDX-License-Identifier: Apache-2.0
"""Shared vocabulary for how a product's supply is triggered.

Underscore-prefixed so model discovery skips it — these are plain constants, not a model.

The three triggers answer one question, "what raises supply for this product", with
mutually exclusive answers:

* **To Stock** — a reorder rule does, when the shelf runs low. Demand is served from
  whatever is on hand.
* **On Demand** — demand does, but only for what stock does not already cover. Free
  stock is reserved against the demand first and only the shortfall is procured.
* **To Order** — demand does, and the supply belongs to that demand alone. Stock on hand
  is neither reserved nor netted, so the units delivered are the ones raised for the
  order. What a configured, project-allocated or serial-traceable item needs, where an
  interchangeable unit off the shelf is not an acceptable substitute.
"""

# Supply is raised by demand rather than by a reorder rule. Everything that asks
# "should this plan procure at all" tests membership here, so a new demand-driven
# trigger is added in one place rather than found by grepping for equality checks.
DEMAND_DRIVEN_TRIGGERS = ("On Demand", "To Order")

# The trigger whose supply is dedicated to the demand that raised it.
DEDICATED_TRIGGER = "To Order"


# Who gets stock first, when several waiting demands want more than there is: the highest
# priority, then the one needed soonest (an undated one last — Postgres sorts NULL last
# ascending), then the one raised first. ONE ordering, used wherever stock is handed out to
# several transfers in turn — the daily sweep, arrival, re-reservation after a shortfall —
# and its mirror image decides who gives stock back first. Each of those used to take
# whatever order its query happened to return; the sweep's was the Transfer default,
# latest-scheduled first, so the orders due last were served first.
# Pinned by inventory/tests/test_reservation_order.py.
RESERVATION_ORDER = ("priority DESC", "scheduled_date ASC", "id ASC")
