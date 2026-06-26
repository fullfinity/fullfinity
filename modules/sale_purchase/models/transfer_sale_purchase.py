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
            # If we have purchase_line but no sale_line, try to derive it
            if line.purchase_line and not line.sale_line:
                await line.fetch_related("purchase_line")
                if line.purchase_line:
                    sale_line = line.purchase_line.sale_line
                    if sale_line:
                        await line.update(sale_line=sale_line.id)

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

    async def _dispatch_supply_action(self, step, product, plans):
        """Own the 'Dropship' supply action. Unlike Buy/Manufacture, dropship isn't
        procured from a delivery transfer — it's created at sale-order confirm (by route
        code) and its lines are excluded from warehouse deliveries, so a Dropship step
        never legitimately reaches here. No-op so the base doesn't raise 'no module
        handles Dropship' if one ever does; sale_purchase handles dropship elsewhere."""
        if step.action == "Dropship":
            return
        return await super()._dispatch_supply_action(step, product, plans)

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
        for plan in plans:
            if plan.sale_line:
                await plan.fetch_related("sale_line")
                if plan.sale_line:
                    await plan.sale_line.fetch_related("order")
                    if plan.sale_line.order:
                        return plan.sale_line.order.id
        return None

    async def _reserve_procured_deliveries(self, purchase_order):
        """Reserve the originating sale order's pending deliveries once a
        procured receipt is validated (make-to-order / buy-to-order flow).

        Resolves the chain entirely by FK — receipt -> PO (purchase_inventory)
        -> PurchaseOrder.sale_order (this bridge) -> SaleOrder deliveries via the
        sale_line FK — rather than matching `origin` strings across documents.
        """
        await purchase_order.fetch_related("sale_order")
        sale_order = purchase_order.sale_order
        if not sale_order:
            return

        # Collect the sale order's delivery transfers via the sale_line FK
        # (SaleOrderLine.move_lines -> TransferLine.transfer).
        await sale_order.fetch_related("lines", "lines__move_lines")
        delivery_ids = set()
        for line in sale_order.lines or []:
            for move in line.move_lines or []:
                if move.transfer_id:
                    delivery_ids.add(move.transfer_id)
        if not delivery_ids:
            return

        Transfer = get_model("Transfer")
        deliveries = await (
            Transfer.filter(id__in=list(delivery_ids), state__in=["Waiting", "Ready"])
            .prefetch_related("transfer_type")
            .all()
        )
        for delivery in deliveries:
            await delivery.fetch_related("transfer_type")
            if not delivery.transfer_type or delivery.transfer_type.move_type != "Delivery":
                continue
            try:
                await delivery.action_reserve_stock()
                await delivery._check_availability()
                await delivery.save()
            except Exception:
                # Never block receipt validation; surface the failure instead
                # of swallowing it silently.
                logger.exception(
                    "MTO delivery reservation failed for delivery %s (receipt %s)",
                    delivery.name,
                    self.name,
                )
