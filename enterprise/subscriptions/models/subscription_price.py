# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class SubscriptionPrice(Model):
    """What a subscription product costs for one billing period — 30 a month, 300 a year.

    A subscription line selling the product takes the price for its subscription's period
    (`Subscription.period_price`), unless its plan or someone on the line set the price. So the
    same product is priced per period in ONE place, and a change of billing period reprices the
    lines that follow it (`Subscription._plan_switch`). A price may be for one variant (a tier);
    one with no variant is for every variant without its own."""

    _verbose_name = "Recurring Price"
    _name_field = "product"
    _order_by = ["interval_unit ASC", "interval_count ASC", "id ASC"]

    product = ManyToOne(
        "Product",
        related_name="recurring_prices",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
    variant = ManyToOne(
        "ProductVariant",
        related_name="recurring_prices",
        description="Variant",
        on_delete="CASCADE",
        filter="Q(product=product)",
        hint="Only for this variant (a tier). Leave blank for every variant without its own price.",
    )
    interval_count = Integer(
        default=1,
        required=True,
        description="Every",
        hint="How many intervals one billing period is: every 1 month, every 3 months.",
    )
    interval_unit = Selection(
        choices=["Day", "Week", "Month", "Year"],
        default="Month",
        required=True,
        description="Interval",
    )
    price = Monetary(
        description="Price",
        currency_field="currency",
        required=True,
        hint="The price for one billing period of this length, before tax.",
    )
    currency = ManyToOne(
        "Currency",
        related_name="subscription_prices",
        required=True,
        description="Currency",
        on_delete="RESTRICT",
        default=lambda self: get_user_company_currency(self),
    )

    async def create(cls, records):
        # A price added from a variant's form names only the variant: it is that variant's
        # product's price for that tier. A DEFAULT, never an override — a product given is kept,
        # and `variant`'s own filter refuses one from another product.
        for record in records:
            if record.get("product") or not record.get("variant"):
                continue
            variant = record["variant"]
            variant_id = variant.id if isinstance(variant, Model) else variant
            found = await get_model("ProductVariant").filter(id=variant_id).first()
            if found:
                record["product"] = found.product_id
        return await super().create(records)

    @staticmethod
    def same_period(price, interval_count, interval_unit):
        """Whether `price` is for a billing period of `interval_count` `interval_unit`."""
        return (max(1, price.interval_count), price.interval_unit) == \
            (max(1, interval_count or 1), interval_unit)

    async def price_for(cls, variant, interval_count, interval_unit, currency, company_id=None,
                        as_of_date=None):
        """What `variant` costs for one billing period of `interval_count` `interval_unit`, in
        `currency` — its own price for that period, else its product's — or None when it has
        none. A price kept in another currency only is converted at the company's rate.

        The one answer to "what does this sell for, per period": a subscription line, a plan
        line and a change of billing period all ask it."""
        variant_id = variant.id if isinstance(variant, Model) else variant
        if not variant_id:
            return None
        found = await cls.prices_of(variant_id)
        here = [p for p in found if cls.same_period(p, interval_count, interval_unit)]
        if not here:
            return None
        # Its own price before its product's; the currency asked for before another.
        here.sort(key=lambda p: (p.variant_id != variant_id,
                                 p.currency_id != (currency.id if currency else None)))
        best = here[0]
        if not currency or best.currency_id == currency.id:
            return best.price
        return await get_model("CurrencyRate").convert(
            best.price, best.currency_id, currency.id, company_id, as_of_date=as_of_date)

    async def prices_of(cls, variant_id):
        """Every recurring price that can apply to the variant `variant_id`: its own, and its
        product's for every variant."""
        variant = await get_model("ProductVariant").filter(id=variant_id).first()
        if not variant:
            return []
        return await cls.filter(
            Q(product=variant.product_id) & (Q(variant=variant_id) | Q(variant__isnull=True))
        ).all()
