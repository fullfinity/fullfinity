# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ProductVariantSubscription(Model):
    """Surface the template's subscription flags on the variant, editable from there.

    `is_subscription`/`recurring_plan` are product-level traits, but lines and
    the portal tier picker work with variants — mirroring them here (like the
    variant already mirrors `sale_price`) lets variant views and queries read
    `variant.is_subscription` / filter `Q(is_subscription=True)` directly instead
    of hopping through `product`. Writable, and shown on the variant form: a document line
    points at a variant, so that is the form a user opens to ask why a line started a
    subscription — the setting writes through to the product (every variant moves together)."""

    __inherit__ = "ProductVariant"

    is_subscription = Boolean(
        related_field="product__is_subscription",
        store=False,
        readonly=False,
        description="Subscription Product",
        hint="Sold on a recurring plan rather than as a one-off. Shared by every variant.",
    )
    recurring_plan = ManyToOne(
        "RecurringPlan",
        related_name="product_variants",
        related_field="product__recurring_plan",
        store=False,
        readonly=False,
        on_delete="SET NULL",
        description="Default Plan",
        hint="Billing cadence used when this product is sold on a subscription. Shared by every variant.",
    )
    subscription_switch_to = ManyToMany(
        "ProductVariant",
        related_name="subscription_switch_from_variants",
        related_field="product__subscription_switch_to",
        store=False,
        readonly=False,
        description="Customers Can Switch To",
        hint="Products a customer may swap this one for on their subscription, from their online "
             "account. Shared by every variant.",
        filter="Q(sale_allowed=True) & Q(product__is_subscription=True)",
    )
