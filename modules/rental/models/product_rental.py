# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from .rental_pricing import cheapest_rental_price


class ProductRental(Model):
    """Rental configuration on the product template: whether it can be rented, its
    duration price tiers, the per-unit security deposit, and the overdue rate."""

    __inherit__ = "Product"

    is_rentable = Boolean(
        default=False,
        description="Can be Rented",
        hint="Offer this product for rent, with duration-based pricing.",
    )
    rental_pricings = OneToMany(
        "RentalPricing",
        related_name="product",
        description="Rental Prices",
        clone=True,
    )
    rental_deposit = Monetary(
        default=0.0,
        description="Security Deposit",
        currency_field="currency",
        company_scoped=True,
        hint="Refundable deposit held per unit while the item is out on rent.",
    )
    # Per-DAY overdue charge for a unit returned late. When zero, the rental's
    # configured late-fee policy (a percentage of the daily rate) applies instead.
    rental_late_fee = Monetary(
        default=0.0,
        description="Late Fee / Day",
        currency_field="currency",
        company_scoped=True,
        hint="Charge per unit per day when returned after the rental end. "
        "Leave at zero to use the global late-fee policy.",
    )

    # How many units the business owns to rent out. Counted per VARIANT (that is what an order
    # line books); this template copy is what a single-variant product shows on its own form,
    # kept in step with its sole variant in both directions by the product's single-variant
    # sync. Without it a product with no variants had nowhere to say how many it owns — its
    # variant form is not reachable — so availability read 0 and every confirm was refused.
    rental_quantity = Float(
        default=0.0,
        description="Units for Rent",
        hint="How many units of this item you own and can rent out at once.",
        precision="uom__rounding",
        suffix_field="uom",
    )

    async def get_rental_price(self, duration_hours):
        """Cheapest price to rent ONE unit of this product for `duration_hours`.

        Resolves against the product's configured period tiers. Falls back to the
        product's sale price prorated by day when no rental tiers exist, so a
        product flagged rentable but not yet priced still quotes something sane
        rather than zero.
        """
        await self.fetch_related("rental_pricings")
        tiers = [(p.period_hours, p.price) for p in (self.rental_pricings or [])]
        price = cheapest_rental_price(tiers, duration_hours)
        if price is None:
            import math

            # Prorate the sale price by day; absorb sub-second window noise so a
            # clean N-day window isn't billed as N+1 days.
            days = max(1, math.ceil((duration_hours or 0) / 24 - 1e-6))
            return (self.sale_price) * days
        return price

    async def rental_daily_rate(self):
        """Best available per-day rate — the Day tier if priced, else a day's worth
        derived from the cheapest tier. Used as the default late-fee basis."""
        return await self.get_rental_price(24)


class ProductVariantRental(Model):
    """Rentable stock is counted per variant: how many physical units the business
    owns and can rent out. The base rental app treats this as the availability
    ceiling; the rental_inventory bridge overrides availability to read real
    warehouse on-hand instead."""

    __inherit__ = "ProductVariant"

    rental_quantity = Float(
        default=0.0,
        description="Units for Rent",
        hint="How many units of this item you own and can rent out at once.",
        precision="uom__rounding",
        suffix_field="uom",
    )

    # The template's rental settings, editable from here: an order line points at a variant,
    # so this is the form a user reaches when they question how the line is charged. Writable
    # related_field — the settings belong to the product, so every variant moves together.
    # (The duration price tiers stay on the template: they are one table for the product.)
    is_rentable = Boolean(
        default=False,
        description="Can be Rented",
        hint="Offer this product for rent, with duration-based pricing. Shared by every variant.",
        related_field="product__is_rentable",
        store=False,
        readonly=False,
    )
    rental_deposit = Monetary(
        default=0.0,
        description="Security Deposit",
        currency_field="currency",
        hint="Refundable deposit held per unit while the item is out on rent. Shared by every variant.",
        related_field="product__rental_deposit",
        store=False,
        readonly=False,
    )
    rental_late_fee = Monetary(
        default=0.0,
        description="Late Fee / Day",
        currency_field="currency",
        hint="Charge per unit per day when returned after the rental end. "
        "Leave at zero to use the global late-fee policy. Shared by every variant.",
        related_field="product__rental_late_fee",
        store=False,
        readonly=False,
    )
