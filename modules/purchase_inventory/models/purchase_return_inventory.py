# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from datetime import date


class PurchaseReturnInventory(Model):
    """Bridge: a confirmed vendor return ships goods back out of stock.

    Base purchase declares `_restock` as a no-op hook and documents that this
    bridge can override it — until now it did not, so confirming a return issued a
    debit note but moved no stock. This override creates an outbound return
    Transfer (stock -> vendor), linked per line to the originating purchase order
    line. When the warehouse validates it, the signed compute_qty_received
    (purchase_order_line_inventory) nets the returned quantity off the order line's
    received figure — receipts and returns share one ledger.

    The transfer is created and confirmed (reserving the stock to send back);
    received does not net until the goods physically leave and the transfer is
    marked Done. Kit lines return as their exploded components, mirroring how the
    receipt was created.
    """

    __inherit__ = "PurchaseReturn"

    # The outbound transfer this return raises on confirm. Gives the record a direct link
    # to its physical movement, and lets the returnable calculation tell a return that has
    # already left the warehouse (netted out of `qty_received`) from one still sitting on
    # the dock. Null when the returned lines weren't stock-tracked.
    shipment = ManyToOne(
        "Transfer",
        related_name="purchase_return",
        on_delete="SET NULL",
        description="Return Shipment",
        hint="The outbound transfer that sends the returned goods back to the vendor",
    )

    async def action_view_shipment(self):
        """Open the outbound transfer this return raised on confirm."""
        await self.fetch_related("shipment")
        if not self.shipment:
            raise UserError(
                "No shipment was created for this return — its lines were billed but "
                "never received (or aren't stock-tracked), so there are no goods to send "
                "back."
            )
        return await get_action(model="Transfer", record_id=self.shipment.id)

    async def _restock(self, product_lines):
        # Confirming a return raises a return delivery (stock → vendor) — inventory records the person
        # confirming may not be able to read or write (a salesperson or buyer without
        # Inventory). The same narrow elevate() as the order's own delivery cascade: the
        # transfer is the return's consequence, not a window into stock.
        with elevate():
            return await self._ship_back_to_vendor(product_lines)

    async def _ship_back_to_vendor(self, product_lines):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Bom = get_model("Bom")

        await self.fetch_related("purchase_order", "company", "vendor")
        order = self.purchase_order
        if not order:
            return
        await order.fetch_related(
            "operation_type", "operation_type__warehouse", "operation_type__default_source_location",
            "vendor", "company",
        )

        warehouse = order.operation_type.warehouse if order.operation_type else None
        company = self.company or order.company
        if not warehouse and company:
            warehouse = await get_model("Warehouse").main_for_company(company.id)
        if not warehouse:
            return  # nothing to ship from

        transfer_type = (
            await TransferType.filter(direction="Outbound", warehouse=warehouse)
            .prefetch_related("default_source_location", "default_dest_location")
            .order_by("sequence ASC")
            .first()
        )
        if not transfer_type:
            return  # no outbound type configured for this warehouse

        regular_lines = []
        kit_lines = []
        for line in product_lines:
            if not line.product_variant:
                continue
            await line.fetch_related("product_variant", "product_variant__product")
            product = line.product_variant.product
            if not product:
                continue
            if product.is_kit:
                kit_lines.append(line)
            elif product.track_inventory:
                regular_lines.append(line)

        if not regular_lines and not kit_lines:
            return

        vendor = self.vendor or order.vendor
        # The goods go back where they came from — the vendor location the order received
        # from — not to the outbound type's default (a CUSTOMER location). Sent to a customer
        # location they read as a sale: the books cost them out against cost of sales
        # instead of unwinding the purchase against GR/IR.
        vendor_location = order.operation_type.default_source_location if order.operation_type else None
        if not vendor_location or vendor_location.location_type != "Supplier":
            vendor_location = transfer_type.default_dest_location
        transfer = await Transfer.create(
            transfer_type=transfer_type.id,
            warehouse=warehouse.id,
            source_location=transfer_type.default_source_location.id if transfer_type.default_source_location else None,
            dest_location=vendor_location.id if vendor_location else None,
            contact=vendor.id if vendor else None,
            scheduled_date=self.return_date or date.today(),
            origin=f"Return {self.name} ({order.name})",
            company=company.id if company else None,
            # Mark as a return: moves record as Internal (so stock->supplier is
            # allowed) and no reservation is taken on the outbound.
            is_return=True,
        )

        for line in regular_lines:
            await line.fetch_related("lot")
            # In the unit the return states it in — the order line's: half a box bought by the
            # box is six units going back, not half of one.
            in_unit = (
                {"uom": line.purchase_order_line.uom_id}
                if line.purchase_order_line and line.purchase_order_line.uom_id else {}
            )
            await TransferPlan.create(
                transfer=transfer.id,
                product_variant=line.product_variant.id,
                quantity=line.quantity,
                **in_unit,
                purchase_line=line.purchase_order_line.id if line.purchase_order_line else None,
                # The draft names one line per received lot/serial, so the outbound
                # reserves that exact stock instead of whatever the removal strategy
                # would have picked — you send back the units the vendor's goods are,
                # not an equivalent quantity of someone else's batch.
                lot=line.lot.id if line.lot else None,
                # What the return says is going back, so the vendor's slip carries the
                # same wording the return was raised with.
                description=await TransferPlan.demand_description(
                    line.description, line.product_variant
                ),
            )

        for line in kit_lines:
            product = line.product_variant.product
            bom = await Bom.find_bom(product=product.id, product_variant=line.product_variant)
            if not bom:
                continue
            components = await bom.get_flattened_components(line.product_variant)
            for variant_id, qty_per_unit in (components or {}).items():
                await TransferPlan.create(
                    transfer=transfer.id,
                    product_variant=variant_id,
                    quantity=line.quantity * qty_per_unit,
                    purchase_line=line.purchase_order_line.id if line.purchase_order_line else None,
                    description=await TransferPlan.demand_description(
                        line.description, line.product_variant
                    ),
                )

        # Outbound: reserve the stock we're sending back, like any delivery.
        await transfer.action_confirm()

        # Link the shipment back to the return so the record can navigate to it — and so
        # the returnable calculation can see whether these goods have actually left.
        await self.update(shipment=transfer.id)
