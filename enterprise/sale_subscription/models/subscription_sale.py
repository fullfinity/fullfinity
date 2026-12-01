# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class SubscriptionSale(Model):
    """Link a subscription back to the sales order that created it. Lives in the
    bridge because the core subscriptions module does not depend on sales."""

    __inherit__ = "Subscription"

    sale_order = ManyToOne(
        "SaleOrder",
        related_name="subscriptions",
        description="Source Order",
        on_delete="SET NULL",
    )


class SaleOrderSubscriptions(Model):
    """Expose the subscriptions spun up from an order + a stat button count."""

    __inherit__ = "SaleOrder"

    subscriptions = OneToMany("Subscription", related_name="sale_order")
    subscriptions_count = Integer(
        aggregate=Count("subscriptions"),
        store=False,
        description="Subscriptions",
    )

    async def action_view_subscriptions(self):
        from fullfinity.engine.action_builder import get_action

        return await get_action(
            identifier="subscription_action",
            global_filter=f"Q(sale_order__id={self.id})",
        )
