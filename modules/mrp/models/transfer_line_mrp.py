# SPDX-License-Identifier: Apache-2.0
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

    async def take_links_from_plans(cls, records):
        """A component row created after confirmation — Reserve Stock, the sweep, a
        component's supply landing — belongs to its order like the rows confirmation made.
        Rows exist only for stock held, so these new rows ARE the reservation, and the
        order's availability badge recomputes from the rows linked to it: an unlinked one
        left the badge at whatever it read when confirmed.

        Only the consuming leg's plans carry the order (earlier legs repeat the same demand
        as staging moves), so the order is found from the transfer itself: up its chain
        (``origin_transfer``) and through its backorders (``backorder_of``) to the leg an
        order picks from or consumes on.
        """
        await super().take_links_from_plans(records)
        wanted = {}
        for record in records:
            if record.get("manufacturing_order"):
                continue
            transfer = record.get("transfer")
            if isinstance(transfer, int):
                transfer_id = transfer
            elif isinstance(transfer, dict):
                transfer_id = transfer.get("id")
            else:
                transfer_id = transfer.id if transfer else None
            if transfer_id:
                wanted.setdefault(transfer_id, []).append(record)
        if not wanted:
            return
        Transfer = get_model("Transfer")
        ManufacturingOrder = get_model("ManufacturingOrder")
        for transfer_id, rows in wanted.items():
            # Elevated: this only stamps the row with the order it belongs to — nothing is
            # shown — and the person reserving a delivery's stock need not be able to read
            # manufacturing orders (a warehouse role without Manufacturing was refused).
            with elevate():
                chain, frontier = {transfer_id}, [transfer_id]
                while frontier:
                    legs = await Transfer.filter(id__in=frontier).values("origin_transfer", "backorder_of").all()
                    frontier = [
                        leg_id for leg in legs for leg_id in (leg.get("origin_transfer"), leg.get("backorder_of"))
                        if leg_id and leg_id not in chain
                    ]
                    chain.update(frontier)
                order = await ManufacturingOrder.filter(
                    Q(picking_transfer__in=list(chain)) | Q(component_transfer__in=list(chain))
                ).values("id").first()
            if order:
                for record in rows:
                    record["manufacturing_order"] = order["id"]

    async def demand_link_vals(self):
        """Report this move's manufacturing-order link (see TransferLine.demand_link_vals)."""
        vals = await super().demand_link_vals()
        if self.manufacturing_order_id:
            vals["manufacturing_order"] = self.manufacturing_order_id
        return vals

    @Model.calculate("transfer_plan", "planned_qty")
    async def compute_demand_qty(self):
        """Get demand from the transfer plan (BOM quantity)."""
        for record in self:
            if record.transfer_plan:
                record.demand_qty = record.transfer_plan.quantity
            else:
                # Fallback: use planned_qty (for manually added lines)
                record.demand_qty = record.planned_qty
