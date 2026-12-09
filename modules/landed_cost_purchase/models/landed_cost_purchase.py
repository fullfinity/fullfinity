# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class LandedCostPurchase(Model):
    """Lets a landed cost name the PURCHASE ORDERS it is for, and spreads it over every
    receipt completed on them.

    A buyer looking at a freight or customs bill knows which order the goods were bought
    on — the receipt is a number the warehouse made up. So the order is what is picked, and
    the receipts follow from it. A charge that belongs to one shipment of an order delivered
    in several still applies to Receipts and picks that one.
    """

    __inherit__ = "LandedCost"

    _selection_add = {"applies_to": ["Purchase Orders"]}
    # Removing this bridge takes its kind with it; such a landed cost reads as Receipts.
    _selection_ondelete = {"applies_to": {"Purchase Orders": "Receipts"}}

    purchase_orders = ManyToMany(
        "PurchaseOrder",
        related_name="landed_costs",
        through="FkLandedCostPurchaseOrder",
        description="Purchase Orders",
        searchable=True,
        clone=False,
        # Only an order something has arrived on has goods to carry the cost.
        filter="Q(receipt_transfers__state='Done')",
    )

    def _default_applies_to(self):
        return "Purchase Orders"

    async def _target_layers(self):
        if self.applies_to != "Purchase Orders":
            return await super()._target_layers()
        await self.fetch_related("purchase_orders")
        order_ids = [order.id for order in self.purchase_orders or []]
        if not order_ids:
            return []
        # Every leg of a multi-step reception names its order; only the dock receipt
        # brought the goods in and carries their cost layers.
        receipts = (
            await get_model("Transfer")
            .filter(
                purchase_order__in=order_ids,
                state="Done",
                transfer_type__move_type="Receipt",
            )
            .order_by("id ASC")
            .all()
        )
        return await self._receipt_layers(receipts)

    async def _unused_target_vals(self):
        vals = await super()._unused_target_vals()
        if self.applies_to != "Purchase Orders":
            await self.fetch_related("purchase_orders")
            if self.purchase_orders:
                vals["purchase_orders"] = [["clear"]]
        return vals

    async def _validate_target_companies(self):
        await super()._validate_target_companies()
        await self.fetch_related("purchase_orders", "company")
        for order in self.purchase_orders or []:
            if self.company and order.company_id and order.company_id != self.company.id:
                raise UserError(
                    t(
                        "Purchase order '{order}' belongs to another company. Everything a "
                        "landed cost applies to must belong to {company}.",
                        order=order.name,
                        company=self.company.name,
                    )
                )


class FkLandedCostPurchaseOrder(Model):
    landed_cost = ManyToOne("LandedCost", related_name="landed_cost_purchase_orders", on_delete="CASCADE")
    purchase_order = ManyToOne("PurchaseOrder", related_name="purchase_order_landed_costs", on_delete="CASCADE")
