# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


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

    # Who the vendor ships to. A dropship never enters our warehouse, so the destination
    # is not implied by anything else on the order — and a PO raised by hand has no sale
    # order to infer it from. Without it `_create_dropship_transfer` addressed the
    # shipment to the VENDOR it came from.
    deliver_to = ManyToOne(
        "Contact",
        related_name="dropship_purchase_orders",
        description="Deliver To",
        on_delete="RESTRICT",
        hint="The customer the vendor ships these goods to. Filled from the sale order "
        "when one drives this purchase; set it yourself on a dropship you raise by hand.",
        # The sale order's destination as soon as one is linked, on every path — the form,
        # a dropship raised by the sale, the API (`compute_deliver_to`).
        calculate="compute_deliver_to",
        store=True,
        readonly=False,
    )

    @Model.calculate("sale_order")
    async def compute_deliver_to(self):
        """Mirror the sale order's destination, so the buyer sees where the goods go without
        opening the sale order. With no sale order, whatever was set by hand stands."""
        await self.fetch_related(
            "sale_order", "sale_order__delivery_address", "sale_order__contact"
        )
        for order in self:
            order.deliver_to = order.sale_order_destination() or order.deliver_to

    def sale_order_destination(self):
        """Where the linked sale order's goods go — its delivery address, else its customer.
        Expects `sale_order` with its addresses loaded."""
        sale = self.sale_order
        if not sale:
            return None
        return sale.delivery_address or sale.contact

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

        # Who receives the goods, from the sale order that drove this PO. The old code
        # fell back to the VENDOR when there was none — addressing the shipment to the
        # supplier it came from. Refuse instead of inventing a recipient: a dropship sent
        # to the wrong place is worse than one that did not go.
        await self.fetch_related(
            "deliver_to", "sale_order", "sale_order__delivery_address", "sale_order__contact"
        )
        delivery_contact = self.deliver_to or self.sale_order_destination()
        if not delivery_contact:
            raise UserError(
                t(
                    "{order} is a dropship, but there is nobody to deliver to. Set "
                    "Deliver To on the order — the vendor ships straight to that customer.",
                    order=self.name or "",
                )
            )

        # Create the dropship transfer.
        #
        # Both document keys are set, and both are load-bearing. A dropship is the one
        # transfer raised by TWO orders at once — the purchase that buys the goods and the
        # sale that sold them — and each document finds its transfers by its own foreign key
        # here (`PurchaseOrder.receipts_count` reads `purchase_order`,
        # `SaleOrder.deliveries_count` reads `sale_order`). Setting neither is what made a
        # dropship real but unreachable: the goods moved and the line quantities updated,
        # while the Receipts and Deliveries buttons on both orders read zero and neither
        # order could open the shipment it had caused.
        transfer_data = dict(
            transfer_type=self.operation_type.id,
            source_location=supplier_loc.id,
            dest_location=customer_loc.id,
            contact=delivery_contact.id,
            scheduled_date=self.expected_date or await company_today(self.company_id),
            origin=self.name,
            company=self.company.id,
            purchase_order=self.id,
        )
        if self.sale_order_id:
            transfer_data["sale_order"] = self.sale_order_id

        # A Transfer requires a warehouse even though a dropship never physically touches
        # ours (it ships Supplier → Customer). Prefer the operation type's warehouse, then
        # the originating order's, then the company's main warehouse.
        warehouse = self.operation_type.warehouse
        if not warehouse and self.sale_order:
            await self.sale_order.fetch_related("warehouse")
            warehouse = self.sale_order.warehouse
        if not warehouse:
            warehouse = await get_model("Warehouse").main_for_company(self.company_id)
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
                # A dropship slip is read by the vendor's warehouse — it carries the line's
                # wording, which on this path is the customer's own (see _create_dropship_purchases).
                description=await TransferPlan.demand_description(
                    line.description, line.product_variant
                ),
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
