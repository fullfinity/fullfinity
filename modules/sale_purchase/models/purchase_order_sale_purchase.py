from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import date


class PurchaseOrderSalePurchase(Model):
    """Extension of PurchaseOrder for dropship/sale order linking."""

    __inherit__ = "PurchaseOrder"

    # Link to originating sale order (for dropship POs)
    sale_order = ManyToOne(
        "SaleOrder",
        related_name="purchase_orders",
        description="Sale Order",
        on_delete="SET NULL",
        hint="Originating sale order (for dropship purchase orders)",
    )

    # =========================================================================
    # RECEIPT OVERRIDE FOR DROPSHIP
    # =========================================================================

    async def _create_receipts(self):
        """Override to create dropship transfer when operation_type is Dropship."""
        await self.fetch_related("operation_type")

        if self.operation_type and self.operation_type.move_type == "Dropship":
            await self._create_dropship_transfer()
        else:
            await super()._create_receipts()

    async def _create_dropship_transfer(self):
        """Create a dropship transfer (Supplier → Customer) for this PO."""
        env = env_ctx.get()
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        Location = get_model("Location")

        await self.fetch_related("lines", "vendor", "company", "sale_order", "operation_type")
        await self.operation_type.fetch_related("warehouse")

        # Get Supplier and Customer locations
        supplier_loc = await Location.filter(location_type="Supplier").first()
        customer_loc = await Location.filter(location_type="Customer").first()
        if not supplier_loc or not customer_loc:
            return

        # Determine the delivery contact from the linked SO
        delivery_contact = None
        if self.sale_order:
            await self.sale_order.fetch_related("delivery_address", "contact")
            delivery_contact = self.sale_order.delivery_address or self.sale_order.contact

        # Create the dropship transfer
        transfer_data = dict(
            transfer_type=self.operation_type.id,
            source_location=supplier_loc.id,
            dest_location=customer_loc.id,
            contact=delivery_contact.id if delivery_contact else (self.vendor.id if self.vendor else None),
            scheduled_date=self.expected_date or date.today(),
            origin=self.name,
            company=self.company.id,
        )

        # A Transfer requires a warehouse even though a dropship never physically touches
        # ours (it ships Supplier → Customer). Prefer the operation type's warehouse, then
        # the originating order's, then any company warehouse.
        warehouse = self.operation_type.warehouse
        if not warehouse and self.sale_order:
            await self.sale_order.fetch_related("warehouse")
            warehouse = self.sale_order.warehouse
        if not warehouse:
            Warehouse = get_model("Warehouse")
            warehouse = await Warehouse.filter(company=self.company.id).first()
        if not warehouse:
            raise UserError(
                "No warehouse available to record the dropship transfer. Configure a "
                "warehouse for the company or the dropship operation type."
            )
        transfer_data["warehouse"] = warehouse.id

        transfer = await Transfer.create(**transfer_data)

        # Create transfer plans with both purchase_line and sale_line links
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue

            await line.fetch_related("product_variant", "uom")

            # Get the linked sale_line from the PO line
            sale_line_id = None
            sale_line = line.sale_line
            if sale_line:
                sale_line_id = sale_line.id

            plan_data = dict(
                transfer=transfer.id,
                product_variant=line.product_variant.id,
                quantity=line.quantity,
                uom=line.uom.id if line.uom else None,
                purchase_line=line.id,
            )

            # Set sale_line on the TransferPlan if available
            if sale_line_id:
                plan_data["sale_line"] = sale_line_id

            await TransferPlan.create(**plan_data)

        # Confirm the transfer
        await transfer.action_confirm()

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_view_sale_order(self):
        """View the linked sales order."""
        if not self.sale_order:
            return

        await self.fetch_related("sale_order")
        so = self.sale_order

        return await get_action(
            model="SaleOrder",
            record_id=so.id,
        )


class PurchaseOrderLineSalePurchase(Model):
    """Extension of PurchaseOrderLine for dropship linking."""

    __inherit__ = "PurchaseOrderLine"

    # Link back to the originating sale order line
    sale_line = ManyToOne(
        "SaleOrderLine",
        related_name="purchase_lines",
        description="Sale Order Line",
        on_delete="SET NULL",
        hint="Originating sale order line (for dropship)",
    )
