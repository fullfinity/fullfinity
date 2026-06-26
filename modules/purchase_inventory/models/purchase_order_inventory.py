from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from datetime import date


class PurchaseOrderInventory(Model):
    """Extension of PurchaseOrder to add inventory/receipt integration."""

    __inherit__ = "PurchaseOrder"

    # === Operation Type ===
    operation_type = ManyToOne(
        "TransferType",
        related_name="purchase_orders",
        description="Operation Type",
        on_delete="SET NULL",
        hint="Receipt or Dropship operation type",
    )

    # === Receipt Status (Computed) ===
    receipt_status = Selection(
        choices=["Nothing to Receive", "To Receive", "Partially Received", "Fully Received"],
        description="Receipt Status",
        calculate="compute_receipt_status",
        store=True,
        clone=False,
    )

    # === Related Documents (Computed) ===
    receipts_count = Integer(
        description="Receipts Count",
        calculate="compute_receipts_count",
        store=False,
    )

    # =========================================================================
    # LIFECYCLE
    # =========================================================================

    async def create(cls, records):
        """Default operation_type to first Receipt transfer type if not set."""
        TransferType = get_model("TransferType")

        for record in records:
            if not record.get("operation_type"):
                # Find default Receipt transfer type
                receipt_type = await TransferType.filter(
                    move_type="Receipt",
                ).first()
                if receipt_type:
                    record["operation_type"] = receipt_type.id

        return await super().create(records)

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    async def _get_billable_qty(self, line):
        """Override base purchase: when bill_policy is 'Received Quantities',
        use the line's `qty_received` (added by TransferLinePurchase) instead
        of the ordered quantity."""
        if self.bill_policy == "Received Quantities":
            return line.qty_received or 0.0
        return await super()._get_billable_qty(line)

    # Re-register compute_bill_status with the extra `lines__qty_received`
    # dependency so that bill status refreshes when receipts post. The
    # actual logic lives on base PurchaseOrder and delegates to the overridden
    # _get_billable_qty above.
    @Model.calculate(
        "lines",
        "lines__qty_billed",
        "lines__quantity",
        "lines__qty_received",
        "bill_policy",
        "state",
    )
    async def compute_bill_status(self):
        await super().compute_bill_status()

    @Model.calculate("lines", "lines__qty_received", "lines__quantity", "state")
    async def compute_receipt_status(self):
        """Compute receipt status based on lines."""
        if self.state not in ["Purchase Order", "Done"]:
            self.receipt_status = "Nothing to Receive"
            return

        await self.fetch_related("lines")

        total_qty = 0.0
        total_received = 0.0
        has_receivable = False

        for line in self.lines or []:
            if line.display_type != "Product":
                continue
            if line.product_variant:
                await line.fetch_related("product_variant")
                await line.product_variant.fetch_related("product")
                product = line.product_variant.product
                is_kit = product and product.is_kit
                if product and (product.track_inventory or is_kit):
                    has_receivable = True
                    total_qty += line.quantity or 0.0
                    total_received += line.qty_received or 0.0

        if not has_receivable:
            self.receipt_status = "Nothing to Receive"
        elif total_received <= 0:
            self.receipt_status = "To Receive"
        elif total_received < total_qty:
            self.receipt_status = "Partially Received"
        else:
            self.receipt_status = "Fully Received"

    @Model.calculate("lines", "lines__move_lines")
    async def compute_receipts_count(self):
        """Count related receipt orders.

        Derived from the transfer-line -> purchase-order-line FK
        (TransferLine.purchase_line), not by matching the free-text `origin`
        string against the order name. `origin` remains a human-readable label.
        """
        if not self.id:
            self.receipts_count = 0
            return

        await self.fetch_related("lines", "lines__move_lines")
        transfer_ids = set()
        for line in self.lines or []:
            for move in line.move_lines or []:
                if move.transfer_id:
                    transfer_ids.add(move.transfer_id)
        self.receipts_count = len(transfer_ids)

    # =========================================================================
    # HOOKS
    # =========================================================================

    async def action_confirm(self):
        """Override to create receipts after confirmation."""
        result = await super().action_confirm()

        await self._create_receipts()

        return result

    async def action_cancel(self):
        """Override to cancel receipts when order is cancelled."""
        await self._cancel_receipts()

        return await super().action_cancel()

    async def action_mark_done(self):
        """Override to check receipt status before marking done."""
        if self.receipt_status not in ["Fully Received", "Nothing to Receive"]:
            raise UserError("Order has pending receipts.")

        return await super().action_mark_done()

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_view_receipts(self):
        """View related receipt orders (resolved via the purchase_line FK)."""
        await self.fetch_related("lines", "lines__move_lines")
        transfer_ids = list(
            {move.transfer_id for line in (self.lines or []) for move in (line.move_lines or []) if move.transfer_id}
        )

        if not transfer_ids:
            return

        if len(transfer_ids) == 1:
            return await get_action(
                model="Transfer",
                record_id=transfer_ids[0],
            )

        return await get_action(
            identifier="receipt_transfer_action",
            global_filter=f"Q(id__in={transfer_ids})",
        )

    # =========================================================================
    # RECEIPT INTEGRATION
    # =========================================================================

    async def _create_receipts(self):
        """Create receipt orders for confirmed purchase order.

        Uses the operation_type set on the PO to determine the transfer type.
        If no operation_type is set, falls back to finding an Inbound transfer type.

        For kit products, explodes the kit into component transfer plans
        so the receipt contains the individual components, not the kit itself.
        """
        env = env_ctx.get()
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Bom = get_model("Bom")

        await self.fetch_related("lines", "operation_type", "vendor", "company")

        # Resolve transfer type from operation_type or fall back to Inbound
        transfer_type = self.operation_type
        if transfer_type:
            await transfer_type.fetch_related("default_dest_location", "default_source_location", "warehouse")
        else:
            # Fall back: find default Inbound transfer type
            Warehouse = get_model("Warehouse")
            warehouse = await Warehouse.filter(company=self.company.id).first()
            if not warehouse:
                return
            transfer_type = (
                await TransferType.filter(
                    direction="Inbound",
                    warehouse=warehouse,
                )
                .prefetch_related("default_dest_location", "warehouse")
                .first()
            )

        if not transfer_type:
            return

        # Collect lines that need receipt (stockable products + kits)
        lines_to_receive = []
        kit_lines = []
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            await line.fetch_related("product_variant", "uom")
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product
            is_kit = product and product.is_kit
            if is_kit:
                kit_lines.append(line)
            elif product and product.track_inventory:
                lines_to_receive.append(line)

        if not lines_to_receive and not kit_lines:
            return

        # Build transfer data
        transfer_data = dict(
            transfer_type=transfer_type.id,
            contact=self.vendor.id if self.vendor else None,
            scheduled_date=self.expected_date or date.today(),
            origin=self.name,
            company=self.company.id,
        )

        if transfer_type.warehouse:
            transfer_data["warehouse"] = transfer_type.warehouse.id
        if transfer_type.default_dest_location:
            transfer_data["dest_location"] = transfer_type.default_dest_location.id
        if transfer_type.default_source_location:
            transfer_data["source_location"] = transfer_type.default_source_location.id

        # Create transfer
        transfer = await Transfer.create(**transfer_data)

        # Create transfer plans for regular products
        for line in lines_to_receive:
            await TransferPlan.create(
                transfer=transfer.id,
                product_variant=line.product_variant.id,
                quantity=line.quantity,
                uom=line.uom.id if line.uom else None,
                purchase_line=line.id,
            )

        # Explode kit products into component transfer plans (recursive)
        for line in kit_lines:
            product = line.product_variant.product

            bom = await Bom.find_bom(product=product.id, product_variant=line.product_variant, type="Kit")

            if not bom:
                continue

            components = await bom.get_flattened_components()

            if not components:
                continue

            for variant_id, qty_per_unit in components.items():
                scaled_qty = (line.quantity or 0) * qty_per_unit
                await TransferPlan.create(
                    transfer=transfer.id,
                    product_variant=variant_id,
                    quantity=scaled_qty,
                    purchase_line=line.id,
                )

        # Confirm the transfer
        await transfer.action_confirm()

    async def _cancel_receipts(self):
        """Cancel related receipt orders."""
        env = env_ctx.get()
        Transfer = get_model("Transfer")

        transfers = await Transfer.filter(
            origin=self.name,
            state__nin=["Done", "Cancelled"],
        ).all()

        for transfer in transfers:
            await transfer.action_cancel()
