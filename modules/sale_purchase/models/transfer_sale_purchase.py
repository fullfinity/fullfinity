# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class TransferLineSalePurchase(Model):
    """Extension of TransferLine for dropship sale_line propagation.

    When a dropship transfer line is created with a purchase_line but no sale_line,
    this looks up the sale_line from the purchase_line's sale_line link — the fallback
    for a plan that carried no sale_line of its own (see `take_links_from_plans`).
    """

    __inherit__ = "TransferLine"

    async def take_links_from_plans(cls, records):
        """A dropship line names its purchase line; the sale line follows from that.

        Runs after the plan links are filled (super), so a purchase line the line took
        from its plan counts too. One query for the whole create.
        """
        await super().take_links_from_plans(records)
        wanted = {}
        for record in records:
            purchase_line = record.get("purchase_line")
            if not purchase_line or record.get("sale_line"):
                continue
            if isinstance(purchase_line, int):
                purchase_line_id = purchase_line
            elif isinstance(purchase_line, dict):
                purchase_line_id = purchase_line.get("id")
            else:
                purchase_line_id = purchase_line.id
            if purchase_line_id:
                wanted.setdefault(purchase_line_id, []).append(record)
        if not wanted:
            return
        rows = (
            await get_model("PurchaseOrderLine").filter(id__in=list(wanted)).include_archived().values("id", "sale_line").all()
        )
        for row in rows:
            if row.get("sale_line"):
                for record in wanted.get(row["id"], ()):
                    record["sale_line"] = row["sale_line"]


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

