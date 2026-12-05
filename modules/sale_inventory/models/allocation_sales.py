# SPDX-License-Identifier: Apache-2.0
"""The door from a sale order: its own lines on the Allocation screen."""
from fullfinity.engine.base import *


class SaleOrderAllocation(Model):
    __inherit__ = "SaleOrder"

    allocation_count = Integer(
        calculate="compute_allocation_count",
        store=False,
        description="Allocation",
    )

    @Model.calculate("state")
    async def compute_allocation_count(self):
        TransferPlan = get_model("TransferPlan")
        ids = [record.id for record in self if record.id]
        counts = {}
        if ids:
            for plan in await TransferPlan.filter(
                    TransferPlan.allocation_demand_q(), sale_line__order__in=ids,
                    transfer__state__in=["Waiting", "Ready"],
            ).prefetch_related("sale_line").all():
                order_id = plan.sale_line.order_id
                counts[order_id] = counts.get(order_id, 0) + 1
        for record in self:
            record.allocation_count = counts.get(record.id, 0)

    async def action_view_allocation(self):
        return await get_action(identifier="allocation_action", global_filter=f"Q(sale_line__order={self.id})")
