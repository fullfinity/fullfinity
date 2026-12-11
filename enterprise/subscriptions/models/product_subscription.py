# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class FkProductSubscriptionSwitch(Model):
    """Junction table for the products a subscription line may be swapped to (`subscription_switch_to`)."""

    _verbose_name = "Subscription Product Switch"

    product = ManyToOne("Product", related_name="subscription_switch_links", on_delete="CASCADE")
    variant = ManyToOne("ProductVariant", related_name="subscription_switch_from_links",
                        on_delete="CASCADE")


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
    # What a customer may swap a subscription line selling this product for, themselves (the
    # line's Change in the portal): the next tier, a bigger server. Variants, because a line
    # sells a variant — list this product's own other variants to let them move between them.
    # Shared by every variant of the product; empty offers no swap. Staff changing a line in
    # the back office are not held to it.
    subscription_switch_to = ManyToMany(
        "ProductVariant",
        through="FkProductSubscriptionSwitch",
        through_fields=("product", "variant"),
        related_name="subscription_switch_from",
        description="Customers Can Switch To",
        hint="Products a customer may swap this one for on their subscription, from their online "
             "account — a higher tier, say. A bigger price is charged from now; a smaller one "
             "starts when the paid period ends. Leave empty and the line can't be swapped.",
        filter="Q(sale_allowed=True) & Q(product__is_subscription=True)",
    )
    recurring_prices = OneToMany(
        "SubscriptionPrice",
        related_name="product",
        clone=True,   # the product's own price list: a duplicate sells at the same prices
        description="Recurring Prices",
    )
