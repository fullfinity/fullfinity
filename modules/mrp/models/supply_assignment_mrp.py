# SPDX-License-Identifier: Apache-2.0
"""A manufacturing order as the supply an order is waiting on — what it is making."""
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q


class SupplyAssignmentMrp(Model):
    __inherit__ = "SupplyAssignment"

    supply_manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="supply_assignments",
        on_delete="CASCADE",
        description="Manufacturing Order",
    )

    async def _supply_label(self):
        if self.supply_manufacturing_order_id:
            await self.fetch_related("supply_manufacturing_order")
            return self.supply_manufacturing_order.name
        return await super()._supply_label()

    async def _incoming_quantity(self):
        if not self.supply_manufacturing_order_id:
            return await super()._incoming_quantity()
        order = await get_model("ManufacturingOrder").filter(id=self.supply_manufacturing_order_id).prefetch_related(
            "uom", "product_variant", "product_variant__product", "product_variant__product__uom").first()
        if not order or order.state in ("Done", "Cancelled") or order.product_variant_id != self.product_variant_id:
            return 0.0
        open_qty = max(0.0, order.quantity - order.qty_produced)
        product_uom = order.product_variant.product.uom
        if order.uom and product_uom and order.uom.id != product_uom.id:
            open_qty = await order.uom.convert(open_qty, product_uom)
        return open_qty

    async def _received_transfer_ids(self):
        ids = list(await super()._received_transfer_ids())
        if self.supply_manufacturing_order_id:
            order = await get_model("ManufacturingOrder").filter(id=self.supply_manufacturing_order_id).first()
            if order and order.finished_transfer_id:
                ids.append(order.finished_transfer_id)
        return ids

    def _supply_keys(self):
        if self.supply_manufacturing_order_id:
            return {"supply_manufacturing_order": self.supply_manufacturing_order_id}
        return super()._supply_keys()

    def _supply_filter(self):
        if self.supply_manufacturing_order_id:
            return Q(supply_manufacturing_order=self.supply_manufacturing_order_id)
        return super()._supply_filter()
