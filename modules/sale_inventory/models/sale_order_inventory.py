from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from datetime import date


class SaleOrderInventory(Model):
    """Extension of SaleOrder to add inventory/delivery integration."""

    __inherit__ = "SaleOrder"

    # === Delivery ===
    warehouse = ManyToOne(
        "Warehouse",
        related_name="sale_orders",
        description="Warehouse",
        on_delete="RESTRICT",
        required=True,
        default=lambda self: self.get_default_warehouse(),
    )

    # === Delivery Status (Computed) ===
    delivery_status = Selection(
        choices=["Nothing to Deliver", "To Deliver", "Partially Delivered", "Fully Delivered"],
        description="Delivery Status",
        calculate="compute_delivery_status",
        store=True,
        clone=False,
    )

    # === Related Documents (Computed) ===
    deliveries_count = Integer(
        description="Deliveries Count",
        calculate="compute_deliveries_count",
        store=False,
    )

    async def get_default_warehouse(self):
        """Get the default warehouse for the user's company."""
        company = await get_user_company(self)
        if company:
            Warehouse = get_model("Warehouse")
            return await Warehouse.filter(company=company).order_by("sequence ASC").first()
        return None

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("lines", "lines__qty_delivered", "lines__quantity", "state")
    async def compute_delivery_status(self):
        """Compute delivery status based on lines."""
        if self.state not in ["Confirmed", "Done"]:
            self.delivery_status = "Nothing to Deliver"
            return

        await self.fetch_related("lines")

        total_qty = 0.0
        total_delivered = 0.0
        has_deliverable = False

        for line in self.lines or []:
            if line.display_type != "Product":
                continue
            # Check if product requires delivery (stockable or kit)
            if line.product_variant:
                await line.fetch_related("product_variant")
                await line.product_variant.fetch_related("product")
                product = line.product_variant.product
                is_kit = product and product.is_kit
                if product and (product.track_inventory or is_kit):
                    has_deliverable = True
                    total_qty += line.quantity or 0.0
                    total_delivered += line.qty_delivered or 0.0

        if not has_deliverable:
            self.delivery_status = "Nothing to Deliver"
        elif total_delivered <= 0:
            self.delivery_status = "To Deliver"
        elif total_delivered < total_qty:
            self.delivery_status = "Partially Delivered"
        else:
            self.delivery_status = "Fully Delivered"

    @Model.calculate("lines", "lines__move_lines")
    async def compute_deliveries_count(self):
        """Count related delivery orders.

        Derived from the precise transfer-line -> sale-order-line FK
        (TransferLine.sale_line), not by matching the free-text `origin`
        string against the order name. `origin` remains a human-readable label.
        """
        # New records have no deliveries
        if not self.id:
            self.deliveries_count = 0
            return

        await self.fetch_related("lines", "lines__move_lines")
        transfer_ids = set()
        for line in self.lines or []:
            for move in line.move_lines or []:
                if move.transfer_id:
                    transfer_ids.add(move.transfer_id)
        self.deliveries_count = len(transfer_ids)

    # =========================================================================
    # HOOKS
    # =========================================================================

    async def action_confirm(self):
        """Override to create deliveries after confirmation."""
        # Call parent action_confirm
        result = await super().action_confirm()

        # Create deliveries for this order
        await self._create_deliveries()

        return result

    async def action_cancel(self):
        """Override to cancel deliveries when order is cancelled."""
        # Cancel related deliveries first
        await self._cancel_deliveries()

        # Call parent action_cancel
        return await super().action_cancel()

    async def action_mark_done(self):
        """Override to check delivery status before marking done."""
        if self.delivery_status not in ["Fully Delivered", "Nothing to Deliver"]:
            raise UserError("Order has pending deliveries.")

        # Call parent action_mark_done
        return await super().action_mark_done()

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_view_deliveries(self):
        """View related delivery orders (resolved via the sale_line FK)."""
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
            identifier="delivery_transfer_action",
            global_filter=f"Q(id__in={transfer_ids})",
        )

    # =========================================================================
    # DELIVERY INTEGRATION
    # =========================================================================

    async def _delivery_excluded_line_ids(self):
        """Sale-order line ids to exclude from warehouse delivery.

        Empty by default. Bridges override it instead of reimplementing
        `_create_deliveries` — e.g. `sale_purchase` excludes dropshipped lines, which
        the vendor ships directly.
        """
        return set()

    async def _create_deliveries(self):
        """Create delivery orders for confirmed order.

        For kit products, explodes the kit into component transfer plans
        so the delivery contains the individual components, not the kit itself.
        Lines returned by `_delivery_excluded_line_ids` (e.g. dropshipped) are skipped.
        """
        env = env_ctx.get()
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Bom = get_model("Bom")

        await self.fetch_related("lines", "warehouse", "delivery_address", "contact", "company")

        excluded_line_ids = await self._delivery_excluded_line_ids()

        # Collect lines that need delivery (stockable products + kits), skipping any
        # excluded (e.g. dropshipped) lines.
        lines_to_deliver = []
        kit_lines = []
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            if line.id in excluded_line_ids:
                continue
            await line.fetch_related("product_variant", "uom")
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product
            is_kit = product and product.is_kit
            if is_kit:
                kit_lines.append(line)
            elif product and product.track_inventory:
                lines_to_deliver.append(line)

        if not lines_to_deliver and not kit_lines:
            return  # Nothing to deliver (e.g. all dropshipped) — no warehouse required

        # A warehouse is only required once we know there's something to deliver.
        if not self.warehouse:
            raise UserError("Please set a warehouse on the sales order before confirming.")

        # Get outbound transfer type
        transfer_type = (
            await TransferType.filter(
                direction="Outbound",
                warehouse=self.warehouse,
            )
            .prefetch_related("default_source_location")
            .first()
        )

        if not transfer_type:
            return  # No transfer type configured

        # Create transfer
        delivery_contact = self.delivery_address or self.contact
        transfer = await Transfer.create(
            transfer_type=transfer_type.id,
            warehouse=self.warehouse.id,
            source_location=transfer_type.default_source_location.id if transfer_type.default_source_location else None,
            contact=delivery_contact.id if delivery_contact else None,
            scheduled_date=self.commitment_date or date.today(),
            origin=self.name,
            company=self.company.id,
        )

        # Create transfer plans for regular products
        for line in lines_to_deliver:
            await line.fetch_related("route")
            await TransferPlan.create(
                transfer=transfer.id,
                product_variant=line.product_variant.id,
                quantity=line.quantity,
                uom=line.uom.id if line.uom else None,
                sale_line=line.id,
                route=line.route.id if line.route else None,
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
                    sale_line=line.id,
                )

        # Confirm the transfer — skip reservation if setting is disabled
        auto_reserve = await get_param("inventory_auto_reserve_on_confirm")
        if auto_reserve is False:
            await transfer.with_ctx(skip_reservation=True).action_confirm()
        else:
            await transfer.action_confirm()

    async def _cancel_deliveries(self):
        """Cancel related delivery orders."""
        env = env_ctx.get()
        Transfer = get_model("Transfer")

        transfers = await Transfer.filter(
            origin=self.name,
            state__nin=["Done", "Cancelled"],
        ).all()

        for transfer in transfers:
            await transfer.action_cancel()
