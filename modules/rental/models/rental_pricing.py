# SPDX-License-Identifier: Apache-2.0
import math
from fullfinity.engine.base import *
from fullfinity.engine.exceptions import ValidationError


# Canonical hour-length of each rental period unit. Duration and every pricing
# tier are normalised to hours so the resolver can compare tiers of different
# units against one arbitrary rental window.
PERIOD_HOURS = {
    "Hour": 1,
    "Day": 24,
    "Week": 24 * 7,
    "Month": 24 * 30,
}
PERIOD_CHOICES = ["Hour", "Day", "Week", "Month"]

# Tolerance (hours) absorbed before rounding a rental window up to whole hours,
# so sub-second clock noise in a window's endpoints isn't billed as an extra hour.
HOUR_EPS = 1e-4

# Hard bound on the DP horizon (hours). Above this a rental is so long that
# hour-granular optimisation is pointless — we fall back to proportional pricing
# on the largest tier. 3 years of hours keeps normal multi-month rentals exact.
_MAX_DP_HOURS = 24 * 366 * 3


def cheapest_rental_price(tiers, duration_hours):
    """Cheapest price to cover `duration_hours` using the product's period tiers.

    `tiers` is a list of ``(unit_hours, price)`` where a rental of that period
    costs ``price`` and covers ``unit_hours`` hours (a tier may be used any
    number of times). The customer is charged for coverage ≥ the window, so a
    6-day rental may be billed as one Week if the weekly rate is cheaper than six
    daily rates — this returns that cheapest decomposition, not a naive
    ceil-of-a-single-tier (which would over- or under-charge on mixed tiers).

    Returns the price as a float, or ``None`` when no tiers are configured.
    """
    tiers = [(int(round(u)), float(p)) for (u, p) in tiers if u and u > 0]
    if not tiers:
        return None
    if duration_hours <= 0:
        return 0.0

    # Charge whole hours, rounding a partial hour up — but absorb sub-second
    # noise (e.g. a window that is 72h + a few microseconds) with a small
    # tolerance so it isn't billed as an extra period.
    target = math.ceil(duration_hours - HOUR_EPS)
    if target <= 0:
        return 0.0

    # Very long rentals: skip the DP, price proportionally on the cheapest
    # per-hour tier (rounded up to whole periods of that tier).
    if target > _MAX_DP_HOURS:
        unit, price = min(tiers, key=lambda t: t[1] / t[0])
        return math.ceil(target / unit) * price

    # cost[i] = cheapest price to cover AT LEAST i hours. Clamping the lookback
    # to 0 lets the final period overshoot the window (renting a full Week to
    # cover the last 2 days), which is exactly the real-world billing rule.
    INF = float("inf")
    cost = [0.0] + [INF] * target
    for i in range(1, target + 1):
        best = INF
        for unit, price in tiers:
            prev = i - unit
            if prev < 0:
                prev = 0
            candidate = cost[prev] + price
            if candidate < best:
                best = candidate
        cost[i] = best
    return cost[target]


class RentalPricing(Model):
    """A duration price tier for a rentable product (e.g. Day = $50, Week = $250).

    A product carries one row per period it prices; the resolver picks the
    cheapest combination for any given rental window (see cheapest_rental_price).
    """

    _verbose_name = "Rental Price"
    _name_field = "product"
    _order_by = ["period_hours ASC", "id ASC"]

    product = ManyToOne(
        "Product",
        related_name="rental_pricings",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
    period = Selection(
        choices=PERIOD_CHOICES,
        default="Day",
        required=True,
        description="Period",
        hint="The rental period this rate covers.",
    )
    price = Monetary(
        default=0.0,
        required=True,
        description="Price",
        currency_field="currency",
        hint="Price to rent one unit for one of these periods.",
    )
    # Normalised length of `period` in hours, stored so the resolver can query
    # and sort tiers without re-deriving the mapping. Kept in sync in create/update.
    period_hours = Integer(
        default=24,
        description="Period Hours",
        calculate="compute_period_hours",
        store=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="rental_pricings_currency",
        description="Currency",
        related_field="product__currency",
        store=False,
        on_delete="SET NULL",
    )

    @Model.calculate("period")
    async def compute_period_hours(self):
        for record in self:
            record.period_hours = PERIOD_HOURS.get(record.period, 24)

    @Model.validate("price")
    def validate_price(self):
        if (self.price) < 0:
            raise ValidationError("Rental price cannot be negative.")
