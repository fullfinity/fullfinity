from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError


class TransferLinePurchase(Model):
    """Extension of TransferLine to link to purchase order lines."""

    __inherit__ = "TransferLine"

    # === Purchase Order Line Link ===
    purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="move_lines",
        description="Purchase Order Line",
        on_delete="SET NULL",
        hint="The purchase order line that created this stock move",
    )

    # =========================================================================
    # HOOKS
    # =========================================================================

    async def create(cls, records):
        """Override create to propagate purchase_line from TransferPlan to TransferLine."""
        result = await super().create(records)

        # Propagate purchase_line from parent TransferPlan if not explicitly set
        for line in result:
            if not line.purchase_line and line.transfer_plan:
                await line.fetch_related("transfer_plan")
                if line.transfer_plan:
                    plan_purchase_line = line.transfer_plan.purchase_line
                    if plan_purchase_line:
                        await line.update(purchase_line=plan_purchase_line.id)

        return result

    async def update(cls, records, **vals):
        """Override update to sync received qty back to purchase order."""
        result = await super().update(records, **vals)

        # If done_qty changed and we have a purchase_line, update purchase order
        if "done_qty" in vals or "state" in vals:
            for record in records:
                if record.purchase_line:
                    await record._sync_received_qty()

        return result

    async def _sync_received_qty(self):
        """Sync received quantity back to the purchase order line."""
        if not self.purchase_line:
            return

        await self.fetch_related("purchase_line", "purchase_line__order")

        env = env_ctx.get()
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        # Force recompute by fetching and saving
        purchase_line = await PurchaseOrderLine.filter(id=self.purchase_line.id).first()
        if purchase_line:
            await purchase_line.compute_qty_received()
            await PurchaseOrderLine.update([purchase_line], qty_received=purchase_line.qty_received)

            # Also update order status
            if purchase_line.order:
                PurchaseOrder = get_model("PurchaseOrder")
                order = await PurchaseOrder.filter(id=purchase_line.order.id).first()
                if order:
                    await order.compute_receipt_status()
                    await PurchaseOrder.update([order], receipt_status=order.receipt_status)

                    # Check if order should be marked as done
                    if (
                        order.receipt_status in ["Fully Received", "Nothing to Receive"]
                        and order.bill_status == "Fully Billed"
                        and order.state == "Purchase Order"
                    ):
                        await PurchaseOrder.update([order], state="Done")


class TransferPlanPurchase(Model):
    """Extension of TransferPlan to link to purchase order lines."""

    __inherit__ = "TransferPlan"

    # === Purchase Order Line Link ===
    purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="transfer_plans",
        description="Purchase Order Line",
        on_delete="SET NULL",
        hint="The purchase order line that created this transfer plan",
    )


class TransferPurchase(Model):
    """Extension of Transfer to add purchase-related fields and methods."""

    __inherit__ = "Transfer"

    # =========================================================================
    # ON ORDER PROCUREMENT
    # =========================================================================

    async def _dispatch_supply_action(self, step, product, plans):
        """Handle the 'Buy' action; defer everything else upstream."""
        if step.action == "Buy":
            return await self._procure_buy(product, plans, step)
        return await super()._dispatch_supply_action(step, product, plans)

    async def _procure_buy(self, product, plans, route_step):
        """Create Purchase Order from demand for 'On Order' products.

        Receives transfer plans (not lines) so procurement works even when
        there's no stock to reserve.

        Vendor selection: best matching ProductVendor entry.
        Pricing: vendor pricelist price first, then product.cost_price fallback.
        """
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        ProductVendor = get_model("ProductVendor")

        await product.fetch_related("uom")

        # Aggregate quantities per variant (in product base UoM)
        variant_qtys = {}
        for plan in plans:
            vid = plan.product_variant.id
            variant_qtys[vid] = variant_qtys.get(vid, 0) + (plan.quantity or 0)

        if not any(q > 0 for q in variant_qtys.values()):
            return

        total_qty = sum(variant_qtys.values())

        # Find vendor from ProductVendor entries
        vendor_entry = await ProductVendor.get_best_vendor(
            product=product,
            quantity=total_qty,
        )
        vendor = None
        if vendor_entry:
            await vendor_entry.fetch_related("vendor", "vendor_uom")
            vendor = vendor_entry.vendor

        if not vendor:
            raise UserError(
                f"Product '{product.name}' is set to 'On Order' + Buy but has no vendor. "
                f"Add a vendor in the product's Purchase tab."
            )

        # Determine line UoM: vendor_uom or product base UoM
        line_uom = None
        if vendor_entry and vendor_entry.vendor_uom:
            line_uom = vendor_entry.vendor_uom
        elif product.uom:
            line_uom = product.uom

        await self.fetch_related("company", "transfer_type")

        # Find the Inbound transfer type for the warehouse
        TransferType = get_model("TransferType")
        receipt_op_type = None
        if self.warehouse:
            receipt_op_type = await TransferType.filter(
                direction="Inbound",
                warehouse=self.warehouse,
            ).first()
        if not receipt_op_type:
            receipt_op_type = await TransferType.filter(
                direction="Inbound",
            ).first()

        # Use the SO name (transfer's origin) as the PO source document
        source_doc = self.origin or self.name

        # Extension hooks: bridge modules narrow reuse scope and add fields
        # to the new PO (e.g. sale_purchase scopes by sale_order so on-order
        # POs stay 1:1 with the SO, and SO-linked POs don't mix with
        # stock-replenishment POs).
        extra_reuse_filter = await self._procure_buy_po_reuse_filter(plans)
        extra_create_vals = await self._procure_buy_po_create_vals(plans)

        # Reuse an existing draft PO for the same vendor/company/operation type
        po = await PurchaseOrder.filter(
            vendor=vendor,
            company=self.company,
            operation_type=receipt_op_type,
            state="RFQ",
            **extra_reuse_filter,
        ).first()

        if po:
            # Append origin for traceability
            if source_doc and source_doc not in (po.origin or ""):
                new_origin = f"{po.origin}, {source_doc}" if po.origin else source_doc
                await po.update(origin=new_origin)
        else:
            po = await PurchaseOrder.create(
                vendor=vendor,
                operation_type=receipt_op_type,
                company=self.company,
                origin=source_doc,
                **extra_create_vals,
            )

        # Load existing PO lines so we can merge quantities for the same variant
        existing_lines = await PurchaseOrderLine.filter(
            order=po,
            display_type="Product",
        ).all()
        existing_by_variant = {line.product_variant.id: line for line in existing_lines if line.product_variant}

        for plan in plans:
            vid = plan.product_variant.id
            if vid in variant_qtys and variant_qtys[vid] > 0:
                qty = variant_qtys.pop(vid)

                # Convert qty from product base UoM to vendor UoM if different
                if line_uom and product.uom and line_uom.id != product.uom.id:
                    qty = await product.uom.convert(qty, line_uom)

                # Get price from vendor pricelist or fall back to cost_price
                unit_price = product.cost_price or 0
                if vendor_entry:
                    unit_price = vendor_entry.price or unit_price

                # Merge into existing line or create new one
                if vid in existing_by_variant:
                    existing_line = existing_by_variant[vid]
                    await existing_line.update(
                        quantity=(existing_line.quantity or 0) + qty,
                    )
                else:
                    await PurchaseOrderLine.create(
                        order=po,
                        display_type="Product",
                        product_variant=plan.product_variant,
                        description=product.name,
                        quantity=qty,
                        unit_price=unit_price,
                        uom=line_uom,
                    )

        if route_step.auto_confirm:
            await po.action_confirm()

    async def _procure_buy_po_reuse_filter(self, plans):
        """Extension hook: extra filter kwargs for the `_procure_buy` PO reuse query.

        Bridge modules override this to narrow the reuse scope (e.g.
        sale_purchase scopes by sale_order so SO-linked POs don't merge
        with stock-replenishment POs).
        """
        return {}

    async def _procure_buy_po_create_vals(self, plans):
        """Extension hook: extra field values for the `_procure_buy` new-PO create.

        Bridge modules override this to inject links like `sale_order` when
        creating a fresh PO from SO-triggered procurement.
        """
        return {}

    # =========================================================================
    # HELPER METHODS
    # =========================================================================

    async def get_purchase_order(self):
        """Get the linked purchase order via the transfer lines' purchase_line FK."""
        await self.fetch_related("lines", "lines__purchase_line")
        for line in self.lines or []:
            if line.purchase_line:
                await line.purchase_line.fetch_related("order")
                if line.purchase_line.order:
                    return line.purchase_line.order
        return None

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_validate(self):
        """Override to trigger MTO delivery reservation after receipt validation."""
        result = await super().action_validate()
        await self._trigger_mto_delivery_reservation()
        return result

    async def _trigger_mto_delivery_reservation(self):
        """After validating a receipt, reserve any deliveries waiting on this stock.

        The receipt -> PO link is resolved via the purchase_line FK
        (get_purchase_order). The PO -> sale order -> delivery link lives in the
        sale_purchase bridge, so the actual reservation is delegated to
        _reserve_procured_deliveries(), which that bridge overrides. Base is a
        no-op because purchase_inventory can't see sales.
        """
        await self.fetch_related("transfer_type")
        if not self.transfer_type or self.transfer_type.move_type != "Receipt":
            return

        po = await self.get_purchase_order()
        if not po:
            return

        await self._reserve_procured_deliveries(po)

    async def _reserve_procured_deliveries(self, purchase_order):
        """Hook: reserve deliveries waiting on stock procured by this PO.

        No-op here; overridden by the sale_purchase bridge, which can walk
        PurchaseOrder.sale_order -> deliveries via FKs.
        """
        return

    async def action_view_purchase_order(self):
        """View the linked purchase order."""
        order = await self.get_purchase_order()
        if not order:
            raise UserError("No purchase order linked to this transfer.")

        return await get_action(
            model="PurchaseOrder",
            global_filter=f"Q(id__eq={order.id})",
        )
