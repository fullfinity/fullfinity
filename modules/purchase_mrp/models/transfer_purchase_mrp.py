# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TransferPurchaseMrp(Model):
    """Join the receipt of a bought component to the production waiting on it.

    A "To Order" component is never served from stock on hand — its supply belongs to the
    order that raised it — so the demand is left unreserved at confirm and the whole of it
    is procured. Something then has to hand those units to that order when they arrive, and
    for a purchase nothing did: `Transfer._reserve_procured_deliveries` is a no-op in
    `purchase_inventory` (which cannot see manufacturing) and `sale_purchase` overrides it
    only for sale orders. So the receipt landed, the stock went on the shelf, and the order
    that had ordered it still read "On Order" with nothing held — the Components tab
    promising "will be reserved automatically once the supply arrives" while nothing was
    listening. Producing then failed, correctly, for want of the supply that had arrived.

    Both halves already existed: purchasing raises the receipt hook, manufacturing has the
    release primitive (`ManufacturingOrder.reserve_pending_components`). Only the link
    between them was missing, which is this module.
    """

    __inherit__ = "Transfer"

    async def _procure_buy_po_reuse_filter(self, plans):
        """Keep one order's dedicated supply out of another's purchase order.

        Reuse is what lets several components land on one PO to a vendor, and it must not
        reach across production runs: units bought for THIS order are the ones this order
        consumes, so a PO carrying another order's demand is not a PO to add to.
        """
        filter_vals = await super()._procure_buy_po_reuse_filter(plans)
        mo_id = await self._resolve_manufacturing_order_id(plans)
        filter_vals["manufacturing_order" if mo_id else "manufacturing_order__isnull"] = mo_id or True
        return filter_vals

    async def _procure_buy_po_create_vals(self, plans):
        create_vals = await super()._procure_buy_po_create_vals(plans)
        mo_id = await self._resolve_manufacturing_order_id(plans)
        if mo_id:
            create_vals["manufacturing_order"] = mo_id
        return create_vals

    async def _resolve_manufacturing_order_id(self, plans):
        """The order behind this demand, off the plans themselves.

        A component pick's plans carry `manufacturing_order` (mrp's own TransferPlan
        extension), so there is nothing to walk: the demand states which order raised it.
        Only one order can be behind a single procurement run — the plans come from one
        transfer — so the first plan that names one answers for all of them.
        """
        for plan in plans or []:
            if plan.manufacturing_order_id:
                return plan.manufacturing_order_id
        return None

    async def _reserve_procured_deliveries(self, purchase_order):
        """Hand the arrived units to the order that ordered them.

        Resolved entirely by FK — receipt → purchase order (`purchase_inventory`) →
        `PurchaseOrder.manufacturing_order` (this bridge) — then delegated to mrp's own
        primitive, so a component released by a purchase and one released by a
        sub-assembly take the identical path.
        """
        await super()._reserve_procured_deliveries(purchase_order)
        await purchase_order.fetch_related("manufacturing_order")
        order = purchase_order.manufacturing_order
        if not order:
            return
        await order.reserve_pending_components()

    async def action_validate(self):
        """Receiving subcontracted goods is what records the vendor's production.

        The vendor's delivery is the only evidence we get that they built anything, so
        it is the event that consumes the components sitting at their site. Receiving
        half an order records half the consumption and leaves the rest owed — the same
        shape as producing half an order in our own factory, and for the same reason:
        the parts for the other half are still on their bench.
        """
        with elevate():
            result = await super().action_validate()
            if self.state == "Done":
                await self._record_subcontracted_production()
        return result

    async def _record_subcontracted_production(self):
        """Produce each subcontract order this receipt delivered against, for the
        quantity that actually arrived."""
        await self.fetch_related("transfer_type")
        if not self.transfer_type or self.transfer_type.move_type != "Receipt":
            return

        ManufacturingOrder = get_model("ManufacturingOrder")
        ProduceWizard = get_model("ProduceWizard")

        await self.fetch_related("lines", "lines__purchase_line")
        received_by_line = {}
        for line in self.lines or []:
            if not line.purchase_line_id or not (line.done_qty):
                continue
            received_by_line[line.purchase_line_id] = (
                received_by_line.get(line.purchase_line_id, 0.0) + line.done_qty
            )

        for purchase_line_id, received in received_by_line.items():
            orders = await ManufacturingOrder.filter(
                subcontract_purchase_line=purchase_line_id,
                state__nin=["Done", "Cancelled"],
            ).order_by("id ASC").all()
            for order in orders:
                # Never record more than the order still owes: the remainder belongs to
                # its backorder, which the produce path raises.
                outstanding = order.quantity - order.qty_produced
                to_produce = min(received, outstanding)
                if to_produce <= 0:
                    continue
                if order.state == "Confirmed":
                    await order.action_start()
                wizard = await ProduceWizard.new(
                    {"manufacturing_order": order.id, "quantity": to_produce}
                )
                await wizard.action_produce()
                received -= to_produce
                if received <= 0:
                    break

