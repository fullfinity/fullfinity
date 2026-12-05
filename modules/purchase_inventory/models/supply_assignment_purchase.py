# SPDX-License-Identifier: Apache-2.0
"""A purchase line as the supply an order is waiting on.

Keyed on the LINE, not the receipt: a vendor that ships in parts brings the rest on a
backorder receipt, and every receipt of the line carries it, so the promise needs no moving.
"""
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q


class SupplyAssignmentPurchase(Model):
    __inherit__ = "SupplyAssignment"

    supply_purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="supply_assignments",
        on_delete="CASCADE",
        description="Purchase Line",
    )

    async def _supply_label(self):
        if self.supply_purchase_line_id:
            await self.fetch_related("supply_purchase_line", "supply_purchase_line__order")
            return self.supply_purchase_line.order.name
        if self.supply_transfer_id:
            await self.fetch_related("supply_transfer", "supply_transfer__purchase_order")
            order = self.supply_transfer.purchase_order
            if order:
                return f"{order.name} · {self.supply_transfer.name}"
        return await super()._supply_label()

    async def _incoming_quantity(self):
        if not self.supply_purchase_line_id:
            return await super()._incoming_quantity()
        line = await get_model("PurchaseOrderLine").filter(id=self.supply_purchase_line_id).prefetch_related(
            "uom", "product_variant", "product_variant__product", "product_variant__product__uom", "order").first()
        if not line or line.order.state == "Cancelled":
            return 0.0
        open_qty = max(0.0, line.quantity - line.qty_received)
        product_uom = line.product_variant.product.uom if line.product_variant else None
        if line.uom and product_uom and line.uom.id != product_uom.id:
            open_qty = await line.uom.convert(open_qty, product_uom)
        return open_qty

    async def _received_transfer_ids(self):
        ids = list(await super()._received_transfer_ids())
        if self.supply_purchase_line_id:
            ids += [
                tid for tid in await get_model("TransferPlan").filter(
                    purchase_line=self.supply_purchase_line_id, transfer__is_return=False,
                ).values_list("transfer", flat=True).all() if tid
            ]
        return ids

    def _supply_keys(self):
        if self.supply_purchase_line_id:
            return {"supply_purchase_line": self.supply_purchase_line_id}
        return super()._supply_keys()

    def _supply_filter(self):
        if self.supply_purchase_line_id:
            return Q(supply_purchase_line=self.supply_purchase_line_id)
        return super()._supply_filter()
