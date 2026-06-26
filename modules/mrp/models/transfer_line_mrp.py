from fullfinity.engine.base import *


class TransferLineMrp(Model):
    """Extension of TransferLine to link to Manufacturing Orders."""

    __inherit__ = "TransferLine"

    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="component_lines",
        description="Manufacturing Order",
        on_delete="SET NULL",
    )

    demand_qty = Float(
        default=0.0,
        description="Demand",
        calculate="compute_demand_qty",
        store=False,
        precision="uom__rounding",
        suffix_field="uom",
    )

    @Model.calculate("transfer_plan", "planned_qty")
    async def compute_demand_qty(self):
        """Get demand from the transfer plan (BOM quantity)."""
        for record in self:
            if record.transfer_plan:
                await record.fetch_related("transfer_plan")
                record.demand_qty = record.transfer_plan.quantity or 0
            else:
                # Fallback: use planned_qty (for manually added lines)
                record.demand_qty = record.planned_qty or 0
