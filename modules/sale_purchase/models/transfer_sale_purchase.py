# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class TransferLineSalePurchase(Model):
    """Extension of TransferLine for dropship sale_line propagation.

    When a dropship transfer line is created with a purchase_line but no sale_line,
    this looks up the sale_line from the purchase_line's sale_line link.

    Both sale_inventory and purchase_inventory bridge modules handle their own
    propagation (sale_line and purchase_line from TransferPlan). This extension
    covers the fallback case where sale_line wasn't on the TransferPlan but
    can be derived from the purchase_line.
    """

    __inherit__ = "TransferLine"

    async def create(cls, records):
        """Override to propagate sale_line from purchase_line for dropship."""
        result = await super().create(records)

        for line in result:
            # If we have purchase_line but no sale_line, try to derive it.
            # Fetch the nested purchase_line.sale_line up front — dereferencing
            # an unfetched relation (sale_line.id below) raises RelationshipError,
            # and the `if sale_line:` guard alone won't fetch it (bool only checks
            # FK existence, it doesn't hydrate the relation).
            if line.purchase_line and not line.sale_line:
                await line.fetch_related("purchase_line", "purchase_line__sale_line")
                if line.purchase_line and line.purchase_line.sale_line:
                    await line.update(sale_line=line.purchase_line.sale_line.id)

        return result


class TransferSalePurchase(Model):
    """Link on-order Buy POs back to the originating SaleOrder.

    The transfer plans carry a sale_line (set by sale_inventory's
    `_create_deliveries`). We walk to the SaleOrder and scope PO reuse
    by it so each SO's on-order POs stay 1:1 with the SO, SO-linked POs
    don't mix with stock-replenishment POs (which have sale_order IS NULL),
    and the link is created directly on the new PO.
    """

    __inherit__ = "Transfer"

    async def _create_chain_transfers(self):
        """A dropship never touches our warehouse, so it must not be chained.

        The dropship transfer is created Suppliers -> Customers, but its operation type is
        `direction: Outbound`, and base chaining maps Outbound to the warehouse's Delivery
        route. That rewrote the transfer to start at Output and raised two internal legs
        (Stock -> Packing Zone -> Output) to feed it — picking OUR stock to supply goods the
        vendor ships direct, and making one dropship look like three deliveries.
        """
        await self.fetch_related("transfer_type")
        if self.transfer_type and self.transfer_type.move_type == "Dropship":
            return
        return await super()._create_chain_transfers()

    async def _procure_buy_po_reuse_filter(self, plans):
        filter_vals = await super()._procure_buy_po_reuse_filter(plans)
        so_id = await self._resolve_sale_order_id(plans)
        filter_vals["sale_order" if so_id else "sale_order__isnull"] = so_id or True
        return filter_vals

    async def _procure_buy_po_create_vals(self, plans):
        create_vals = await super()._procure_buy_po_create_vals(plans)
        so_id = await self._resolve_sale_order_id(plans)
        if so_id:
            create_vals["sale_order"] = so_id
        return create_vals

    async def _resolve_sale_order_id(self, plans):
        # Shared resolver lives on Transfer (sale_inventory) so Buy and Manufacture
        # link their supply document back to the sale order the same way.
        return await self.resolve_sale_order_id_from_plans(plans)

    async def _reserve_procured_deliveries(self, purchase_order):
        """Reserve the originating sale order's pending deliveries once a
        procured receipt is validated (make-to-order / buy-to-order flow).

        Resolves the chain by FK — receipt -> PO (purchase_inventory) ->
        PurchaseOrder.sale_order (this bridge) — then delegates to the shared
        SaleOrder.reserve_pending_deliveries() primitive so Buy and Manufacture
        release deliveries identically.

        CHAINS FIRST, and must: this is an extension hook, and more than one bridge
        answers it — `purchase_mrp` releases the manufacturing order a component was
        bought for. Whichever module composes last wins the call, so an override that
        returns without calling `super()` silently deletes every other module's. It did:
        a receipt for a sale-driven production run released the delivery and left the
        manufacturing order that ordered the component still reading "On Order", with the
        goods on the shelf and nothing anywhere saying why. Nothing raises — the other
        override simply never runs, and only on the installs where both are present.
        """
        await super()._reserve_procured_deliveries(purchase_order)
        await purchase_order.fetch_related("sale_order")
        sale_order = purchase_order.sale_order
        if not sale_order:
            return
        await sale_order.reserve_pending_deliveries()
