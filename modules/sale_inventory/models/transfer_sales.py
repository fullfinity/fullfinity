from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError


class TransferLineSales(Model):
    """Extension of TransferLine to link to sales order lines."""

    __inherit__ = "TransferLine"

    # === Sales Order Line Link ===
    sale_line = ManyToOne(
        "SaleOrderLine",
        related_name="move_lines",
        description="Sales Order Line",
        on_delete="SET NULL",
        hint="The sales order line that created this stock move",
    )

    # =========================================================================
    # HOOKS
    # =========================================================================

    async def create(cls, records):
        """Override create to propagate sale_line from TransferPlan to TransferLine."""
        result = await super().create(records)

        # Propagate sale_line from parent TransferPlan if not explicitly set
        for line in result:
            if not line.sale_line and line.transfer_plan:
                await line.fetch_related("transfer_plan")
                if line.transfer_plan:
                    plan_sale_line = line.transfer_plan.sale_line
                    if plan_sale_line:
                        await line.update(sale_line=plan_sale_line.id)

        return result

    async def update(cls, records, **vals):
        """Override update to sync delivered qty back to sale order."""
        result = await super().update(records, **vals)

        # If done_qty changed and we have a sale_line, update sale order
        if "done_qty" in vals:
            for record in records:
                if record.sale_line:
                    await record._sync_delivered_qty()

        return result

    async def _sync_delivered_qty(self):
        """Sync delivered quantity back to the sale order line."""
        if not self.sale_line:
            return

        await self.fetch_related("sale_line", "sale_line__order")

        # Trigger recompute of qty_delivered on sale line
        env = env_ctx.get()
        SaleOrderLine = get_model("SaleOrderLine")

        # Force recompute by fetching and saving
        sale_line = await SaleOrderLine.filter(id=self.sale_line.id).first()
        if sale_line:
            await sale_line.compute_qty_delivered()
            await SaleOrderLine.update([sale_line], qty_delivered=sale_line.qty_delivered)

            # Also update order status
            if sale_line.order:
                SaleOrder = get_model("SaleOrder")
                order = await SaleOrder.filter(id=sale_line.order.id).first()
                if order:
                    await order.compute_delivery_status()
                    await SaleOrder.update([order], delivery_status=order.delivery_status)

                    # Check if order should be marked as done
                    if (
                        order.delivery_status in ["Fully Delivered", "Nothing to Deliver"]
                        and order.invoice_status == "Fully Invoiced"
                        and order.state == "Confirmed"
                    ):
                        await SaleOrder.update([order], state="Done")


class TransferPlanSales(Model):
    """Extension of TransferPlan to link to sales order lines."""

    __inherit__ = "TransferPlan"

    # === Sales Order Line Link ===
    sale_line = ManyToOne(
        "SaleOrderLine",
        related_name="transfer_plans",
        description="Sales Order Line",
        on_delete="SET NULL",
        hint="The sales order line that created this transfer plan",
    )


class TransferSales(Model):
    """Extension of Transfer to add sales-related fields and methods."""

    __inherit__ = "Transfer"

    # Note: the sale order is resolved via the precise transfer-line ->
    # sale-order-line FK (TransferLine.sale_line), not by matching the
    # free-text `origin` string. `origin` is kept purely as a display label.

    # =========================================================================
    # HELPER METHODS
    # =========================================================================

    async def get_sale_order(self):
        """Get the linked sales order via the transfer lines' sale_line FK."""
        await self.fetch_related("lines", "lines__sale_line")
        for line in self.lines or []:
            if line.sale_line:
                await line.sale_line.fetch_related("order")
                if line.sale_line.order:
                    return line.sale_line.order
        return None

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_view_sale_order(self):
        """View the linked sales order."""
        order = await self.get_sale_order()
        if not order:
            raise UserError("No sales order linked to this transfer.")

        return await get_action(
            model="SaleOrder",
            global_filter=f"Q(id__eq={order.id})",
        )
