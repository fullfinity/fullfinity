# SPDX-License-Identifier: Apache-2.0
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

    async def demand_link_vals(self):
        """Report this move's sale-line link (see TransferLine.demand_link_vals)."""
        vals = await super().demand_link_vals()
        if self.sale_line_id:
            vals["sale_line"] = self.sale_line_id
        return vals

    # =========================================================================
    # HOOKS
    # =========================================================================

    async def create(cls, records):
        """Override create to propagate sale_line from TransferPlan to TransferLine."""
        result = await super().create(records)

        # Propagate sale_line from parent TransferPlan if not explicitly set
        for line in result:
            await line.fetch_related("sale_line", "transfer_plan", "transfer_plan__sale_line")
            if not line.sale_line and line.transfer_plan:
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
            await SaleOrderLine.update([sale_line], ctx={"delivery_sync": True}, qty_delivered=sale_line.qty_delivered)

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
        # Allocation is searched by the sale order a row serves ("S00042").
        searchable=["order__name"],
        hint="The sales order line that created this transfer plan",
        # Not carried onto a DUPLICATE (see TransferPlan.origin_model): the order resolves
        # its deliveries and `qty_delivered` through this FK, so a copy holding it would
        # show up as another delivery for the same line and, once validated, deliver it
        # twice. `demand_link_vals` below is the backorder/return path and keeps it.
        clone=False,
    )

    async def demand_link_vals(self):
        """Carry the sale line onto a plan derived from this one (backorder, return).

        A delivery backorder that loses this FK stops existing as far as the order is
        concerned: `qty_delivered` (fed by the moves' sale_line), the Deliveries count
        and button, the make-to-order re-reservation sweep, and deferred-COGS
        recognition all resolve deliveries through it.
        """
        vals = await super().demand_link_vals()
        if self.sale_line_id:
            vals["sale_line"] = self.sale_line_id
        return vals


class TransferSales(Model):
    """Extension of Transfer to add sales-related fields and methods."""

    __inherit__ = "Transfer"

    # The order this transfer delivers for — set on the leg the order raises, and carried
    # down every following leg by `flow_carried_values` below.
    #
    # It is a real foreign key rather than a match on the free-text `origin` label, which
    # is what "which transfers belong to this order?" used to be answered with. `origin` is
    # written for a human to read and nothing enforces it: an order name change or a route
    # that overwrites it silently changes a count. This cannot drift.
    #
    # `SET NULL`, never CASCADE: deleting an order must not delete the goods movements it
    # caused. A transfer that outlives its order keeps its history and simply stops being
    # attributed to one.
    sale_order = ManyToOne(
        "SaleOrder",
        related_name="delivery_transfers",
        description="Sales Order",
        on_delete="SET NULL",
        index=True,
        # A DUPLICATE is a new delivery, not another leg of the original's flow. Cloned
        # it would join the order's count and the order would report a shipment that
        # never belonged to it — the same reason `origin` is not cloned either.
        clone=False,
    )

    def flow_carried_values(self):
        """Carry the order down the chain, so every leg of a multi-step delivery names it.

        This is what lets the count be one indexed lookup instead of a walk: the pick and
        the pack are as much this order's delivery as the shipment, and the demand FK is
        deliberately NOT propagated to them (it would make every internal hop's moves count
        against the order line — a 4-unit two-step delivery reporting 8 delivered).
        """
        vals = super().flow_carried_values()
        if self.sale_order_id:
            vals["sale_order"] = self.sale_order_id
        return vals

    # =========================================================================
    # HELPER METHODS
    # =========================================================================

    async def is_customer_return(self):
        """Whether this transfer brings back goods a customer was delivered.

        Two shapes reach here: a return raised from the delivery itself (`is_return`), and
        the inbound receipt a confirmed customer return raises (`SaleReturn.receipt`, or a
        backorder split off it). Linkage to a sale line alone does NOT say it — a purchase
        bought for a sale order receives with that order's sale line on it, and is a
        purchase, not a return.
        """
        if self.is_return:
            return await self.get_sale_order() is not None
        Transfer = get_model("Transfer")
        root = self
        seen = {self.id}
        while root.backorder_of_id and root.backorder_of_id not in seen:
            seen.add(root.backorder_of_id)
            parent = await Transfer.filter(id=root.backorder_of_id).first()
            if not parent:
                break
            root = parent
        # A trusted cross-domain read: the warehouse validating the receipt need not be able
        # to open the return document to have its goods valued correctly.
        with elevate():
            return await get_model("SaleReturn").filter(receipt=root.id).exists()

    async def get_sale_order(self):
        """Get the linked sales order via the transfer lines' sale_line FK."""
        await self.fetch_related("lines", "lines__sale_line")
        for line in self.lines or []:
            if line.sale_line:
                await line.sale_line.fetch_related("order")
                if line.sale_line.order:
                    return line.sale_line.order
        return None

    async def resolve_sale_order_id_from_plans(self, plans):
        """Resolve the originating sale order id from a list of transfer plans.

        Shared by the On-Demand supply bridges (Buy, Manufacture) so a procured
        supply document (PO/MO) names the sale order whose demand triggered it — a
        reference people follow; handing the goods over follows the supply assignment.
        Returns the id of the first plan's sale order, or None for non-sales-driven
        procurement.
        """
        for plan in plans:
            await plan.fetch_related("sale_line")
            if plan.sale_line:
                await plan.sale_line.fetch_related("order")
                if plan.sale_line.order:
                    return plan.sale_line.order.id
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

    async def _plan_procurement_trigger(self, plan, product):
        """Let the sale line decide WHEN to supply, when it says so.

        Blank on the line means "use the product's setting", which is the default and keeps
        existing behaviour untouched. Set, it wins — so a salesperson can have one line of
        an otherwise stocked product procured on demand without changing the product for
        every other order.

        A chained leg's own plan has NO sale_line, and deliberately so: an internal leg
        carrying the demand FK would double-count delivered quantity. So walk up the
        origin chain to the leg that does have it. This is a read-only lookup — it answers
        "what did the customer ask for" without attributing the delivery to this leg.

        A KIT line reaches here through its components: the bundle explodes into a plan per
        component, each stamped with the kit's `sale_line` (that is how delivered quantity
        gets back to the order). The override still wins there, and deliberately so — asking
        for a kit On Demand or To Order is asking for its parts, and it is the same
        instruction Dropship carries on the same field. What must NOT reach the components is
        the kit *product's* own Procurement: a phantom is never stocked, bought or made, so
        its setting is not an instruction about anything. It used to arrive here anyway,
        copied onto the line by the product-selection effect, and overrode a component that
        plainly said "To Stock" — raising a supply order for it, and failing outright where
        the component had a Buy route and no vendor. That copy is what was fixed (a kit line
        is left blank, so a value here is always a human's choice); this stays as it was.
        """
        sale_line = await self._demand_sale_line_for(plan)
        if sale_line and sale_line.procurement:
            return sale_line.procurement
        return await super()._plan_procurement_trigger(plan, product)

    async def _demand_sale_line_for(self, plan):
        """The sale line behind this plan, following the chain when the leg has none."""
        await plan.fetch_related("sale_line")
        if plan.sale_line:
            return plan.sale_line

        TransferPlan = get_model("TransferPlan")
        seen = set()
        current = self
        while current and current.id not in seen:
            seen.add(current.id)
            await current.fetch_related("origin_transfer")
            current = current.origin_transfer
            if not current:
                break
            upstream = await TransferPlan.filter(
                transfer=current.id, product_variant=plan.product_variant_id
            ).prefetch_related("sale_line").all()
            for candidate in upstream:
                if candidate.sale_line:
                    return candidate.sale_line
        return None

    async def action_validate(self):
        """After a transfer is validated, refresh delivered qty on linked sale lines.

        The per-line `done_qty` sync (TransferLineSales) runs when done_qty is
        written, which is *before* `action_validate` flips the transfer to Done —
        so at that point compute_qty_delivered (which counts only Done moves) still
        sees the old state. The Done transition itself carries no done_qty write,
        so it must re-trigger the (signed) recompute here. This is what makes a
        real delivery raise delivered, and a validated *return* net it back down.
        """
        result = await super().action_validate()
        if self.state == "Done":
            await self._resync_sale_lines_delivered()
            await self._resync_sale_return_receipt()
        return result

    async def _resync_sale_return_receipt(self):
        """Refresh the receipt standing of the customer return this transfer belongs to.

        A return's `receipt_status` is derived from its receipt's progress, and the Done
        transition carries no write to the return — so, exactly like the delivered
        quantity above, it has to be pushed from here. Backorders are followed back to
        the transfer the return actually links to: the balance of a short receipt is a
        different transfer, but it is the same return's goods arriving.
        """
        Transfer = get_model("Transfer")
        SaleReturn = get_model("SaleReturn")

        root = self
        seen = {root.id}
        while root.backorder_of_id:
            parent = await Transfer.filter(id=root.backorder_of_id).first()
            if not parent or parent.id in seen:
                break
            seen.add(parent.id)
            root = parent

        # Elevated: this is DERIVED bookkeeping the Done transition owes the return, not an
        # action the operator asked for on it. The person validating a receipt is a warehouse
        # user, who has no grant on SaleReturn and needs none — without this, scanning the last
        # line of a customer return fails the whole validation with "not allowed to read
        # SaleReturn", and the transfer they did complete reports as an error.
        with elevate():
            sale_return = await SaleReturn.filter(receipt=root.id).first()
            if sale_return:
                await sale_return.sync_receipt_status()

    async def _resync_sale_lines_delivered(self):
        await self.fetch_related("lines", "lines__sale_line")
        SaleOrderLine = get_model("SaleOrderLine")
        seen = set()
        refreshed = []
        for line in self.lines or []:
            sol = line.sale_line
            if not sol or sol.id in seen:
                continue
            seen.add(sol.id)
            fresh = await SaleOrderLine.filter(id=sol.id).first()
            if not fresh:
                continue
            await fresh.compute_qty_delivered()
            await SaleOrderLine.update(
                [fresh], ctx={"delivery_sync": True}, qty_delivered=fresh.qty_delivered
            )
            refreshed.append(fresh)
        # The goods have left, so the cost layers now say what they cost: the line's cost
        # turns from the product's estimate into that figure (SaleOrderLine.compute_cost).
        # Nothing the line declares changed — the layers live on another table — so it is
        # told, the same way the delivered quantity is.
        if refreshed:
            await SaleOrderLine.recompute(refreshed, "cost")

    async def action_create_return(self):
        """Inventory door: on a sale-linked delivery, hand off to the *sales* return flow.

        Returning goods that went out against a sales order is a customer return, not a
        bare reverse transfer: it nets the sale line's delivered quantity and issues a
        credit note, and it's owned by the *order*, not this picking. So rather than
        silently minting a SaleReturn + credit note from an inventory screen (magic the
        warehouse user can't see and, for an inventory-only user, has no access to), this
        button just *routes* to the order's return wizard for a user who can run it, and
        tells an inventory-only user where the return actually lives. Nothing is created
        here. Non-sale transfers fall through to the generic reverse-transfer behavior.
        """
        await self.fetch_related("transfer_type")
        direction = self.transfer_type.direction if self.transfer_type else None
        if direction == "Outbound":
            order = await self.get_sale_order()
            if order:
                if not self._user_can_return_sales():
                    raise UserError(
                        t(
                            "Return these from sales order {order} — a customer return is "
                            "registered there, by a sales user.",
                            order=order.name,
                        )
                    )
                return await order.action_return_items()
        return await super().action_create_return()

    def _user_can_return_sales(self):
        """Whether the current user may run the sales return flow (create a SaleReturn).

        Keys on the same model-access the flow ultimately needs (SaleReturn create),
        read from the cached user registry — so an inventory-only user (no Sales access)
        is refused here instead of hitting a raw permission error deeper in the wizard.
        """
        env = env_ctx.get()
        user_data = env.user_data if env else {}
        if "core_admin" in user_data.get("group_names", []):
            return True
        return any(
            ma.get("model") == "SaleReturn" and ma.get("create")
            for ma in user_data.get("model_access", [])
        )
