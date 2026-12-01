# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action


class ManufacturingOrderPurchaseMrp(Model):
    """The purchase order a subcontractor is performing this production against.

    Distinct from `PurchaseOrder.manufacturing_order`, which points the other way: that
    is a purchase raised to SUPPLY an order's components, this is a purchase whose line
    IS the production. The two links exist for opposite reasons and a record can carry
    both — a subcontracted order whose own components were bought in.
    """

    __inherit__ = "ManufacturingOrder"

    subcontract_purchase_order = ManyToOne(
        "PurchaseOrder",
        related_name="subcontract_orders",
        description="Subcontracted On",
        on_delete="SET NULL",
        hint="The purchase order this production was given out on. The vendor delivers "
             "the finished goods against it, and receiving them records what they used.",
        # Execution history, not part of the recipe: duplicating an order must not
        # attach the copy to a purchase somebody already placed.
        clone=False,
    )

    subcontract_purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="subcontract_orders",
        description="Subcontracted Line",
        on_delete="SET NULL",
        hint="The ordered line this production fulfils.",
        clone=False,
    )

    async def delivers_own_finished_goods(self):
        """False once a purchase receipt is what brings these goods in.

        The vendor hands the finished goods over on their own delivery, which we book as
        the receipt of that purchase order. Producing the order records the components
        they used; booking the output here as well would create the same units twice.
        """
        if self.subcontract_purchase_order_id:
            return False
        return await super().delivers_own_finished_goods()


    async def action_view_subcontract_purchase_order(self):
        """Open the purchase order this production was given out on."""
        if not self.subcontract_purchase_order_id:
            raise UserError(t("This order was not given out on a purchase order."))
        return await get_action(
            model="PurchaseOrder", record_id=self.subcontract_purchase_order_id
        )
