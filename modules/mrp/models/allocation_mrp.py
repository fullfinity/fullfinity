# SPDX-License-Identifier: Apache-2.0
"""Assigning what a manufacturing order will make, from the Allocation screen."""
from fullfinity.engine.base import *


class AllocationAssignWizardMrp(Model):
    __inherit__ = "AllocationAssignWizard"

    _selection_add = {"source": ["Manufacturing Order"]}
    _selection_ondelete = {"source": {"Manufacturing Order": "Stock on Hand"}}

    supply_manufacturing_order = ManyToOne(
        "ManufacturingOrder", related_name="assign_wizards", on_delete="CASCADE",
        description="Manufacturing Order",
        filter="Q(state__in=['Confirmed', 'In Progress'], product_variant=product_variant)",
    )

    async def _supply(self):
        if self.source == "Manufacturing Order":
            if not self.supply_manufacturing_order_id:
                raise UserError(t("Choose the manufacturing order to assign from."))
            return {"supply_manufacturing_order": self.supply_manufacturing_order_id}
        return await super()._supply()


class ManufacturingOrderAllocation(Model):
    """The door from a manufacturing order: the orders waiting on what it makes."""

    __inherit__ = "ManufacturingOrder"

    allocation_count = Integer(
        calculate="compute_allocation_count",
        store=False,
        description="Allocation",
    )

    @Model.calculate("product_variant", "state")
    async def compute_allocation_count(self):
        TransferPlan = get_model("TransferPlan")
        variants = sorted({record.product_variant_id for record in self if record.product_variant_id})
        counts = {}
        if variants:
            for plan in await TransferPlan.filter(
                    TransferPlan.allocation_demand_q(), product_variant__in=variants,
                    transfer__state__in=["Waiting", "Ready"],
            ).with_fields("product_variant").all():
                counts[plan.product_variant_id] = counts.get(plan.product_variant_id, 0) + 1
        for record in self:
            active = record.state not in ("Done", "Cancelled")
            record.allocation_count = counts.get(record.product_variant_id, 0) if active else 0

    async def action_view_allocation(self):
        return await get_action(identifier="allocation_action",
                                global_filter=f"Q(product_variant={self.product_variant_id})")
