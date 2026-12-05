# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ProductSubscription(Model):
    """Adds subscription flags to the product template. A product flagged as a
    subscription, when confirmed on a sales order, spins up a Subscription on
    the linked plan (via the sale_subscription bridge)."""

    __inherit__ = "Product"

    is_subscription = Boolean(
        default=False,
        description="Subscription Product",
        hint="Sold on a recurring plan rather than as a one-off",
    )
    recurring_plan = ManyToOne(
        "RecurringPlan",
        related_name="products",
        description="Default Plan",
        hint="Billing cadence used when this product is sold on a subscription",
        on_delete="SET NULL",
    )
    recurring_prices = OneToMany(
        "SubscriptionPrice",
        related_name="product",
        clone=True,   # the product's own price list: a duplicate sells at the same prices
        description="Recurring Prices",
    )
