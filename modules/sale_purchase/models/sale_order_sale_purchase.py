from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError
from datetime import date


class SaleOrderSalePurchase(Model):
    """Extension of SaleOrder for dropship/auto-purchase functionality."""

    __inherit__ = "SaleOrder"

    # === Related Purchases (Computed) ===
    purchase_count = Integer(
        description="Purchases Count",
        calculate="compute_purchase_count",
        store=False,
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate()
    async def compute_purchase_count(self):
        """Count related purchase orders."""
        if not self.id:
            self.purchase_count = 0
            return

        env = env_ctx.get()
        PurchaseOrder = get_model("PurchaseOrder")

        count = await PurchaseOrder.filter(sale_order=self.id).count()
        self.purchase_count = count

    # =========================================================================
    # HOOKS
    # =========================================================================

    async def action_confirm(self):
        """Override to create dropship POs after confirmation."""
        result = await super().action_confirm()

        await self._create_dropship_purchases()

        return result

    async def _delivery_excluded_line_ids(self):
        """Exclude dropshipped lines from warehouse deliveries — the vendor ships them
        directly. The base delivery logic (sale_inventory) handles everything else
        (warehouse, routes, kits, auto-reservation), so we only declare which lines to
        skip rather than reimplementing delivery creation."""
        Route = get_model("Route")
        dropship_route = await Route.filter(code="DROPSHIP", active=True).first()
        if not dropship_route:
            return set()

        await self.fetch_related("lines")
        excluded = set()
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            await line.fetch_related("product_variant")
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product
            if product:
                await product.fetch_related("routes")
                if any(r.id == dropship_route.id for r in (product.routes or [])):
                    excluded.add(line.id)
        return excluded

    # =========================================================================
    # DROPSHIP PURCHASE CREATION
    # =========================================================================

    async def _create_dropship_purchases(self):
        """Create purchase orders for dropship lines grouped by vendor."""
        env = env_ctx.get()
        Route = get_model("Route")
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        ProductVendor = get_model("ProductVendor")
        TransferType = get_model("TransferType")

        dropship_route = await Route.filter(code="DROPSHIP", active=True).first()
        if not dropship_route:
            return

        # Find the Dropship operation type
        dropship_op_type = await TransferType.filter(move_type="Dropship").first()
        if not dropship_op_type:
            return

        await self.fetch_related("lines", "contact", "company", "currency", "delivery_address")

        # Group dropship lines by vendor
        vendor_lines = {}  # vendor_id -> [(so_line, product)]
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue

            await line.fetch_related("product_variant", "uom")
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product
            if not product:
                continue

            await product.fetch_related("routes")
            if not any(r.id == dropship_route.id for r in (product.routes or [])):
                continue

            # Find vendor from vendor pricelists
            vendor_entry = await ProductVendor.get_best_vendor(
                product=product,
                quantity=line.quantity or 1.0,
                product_variant=line.product_variant,
            )
            if not vendor_entry:
                continue
            await vendor_entry.fetch_related("vendor")
            vendor = vendor_entry.vendor
            if not vendor:
                continue

            vendor_id = vendor.id
            if vendor_id not in vendor_lines:
                vendor_lines[vendor_id] = []
            vendor_lines[vendor_id].append((line, product))

        if not vendor_lines:
            return

        # Create a PO per vendor
        for vendor_id, lines_products in vendor_lines.items():
            po = await PurchaseOrder.create(
                vendor=vendor_id,
                company=self.company.id,
                origin=self.name,
                expected_date=self.commitment_date or date.today(),
                sale_order=self.id,
                operation_type=dropship_op_type.id,
            )

            for so_line, product in lines_products:
                # Get cost price for the vendor
                price = so_line.product_variant.cost_price or 0.0
                if not price and product:
                    price = product.cost_price or 0.0

                # Create PO line linked back to SO line
                po_line = await PurchaseOrderLine.create(
                    order=po.id,
                    display_type="Product",
                    product_variant=so_line.product_variant.id,
                    description=so_line.description,
                    quantity=so_line.quantity,
                    uom=so_line.uom.id if so_line.uom else None,
                    unit_price=price,
                    sale_line=so_line.id,
                )

                # Link SO line to PO line
                SaleOrderLine = get_model("SaleOrderLine")
                await SaleOrderLine.update([so_line], purchase_line=po_line.id)

            # Confirm the PO (which will trigger _create_receipts with dropship logic)
            await po.action_confirm()

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_view_purchases(self):
        """View related purchase orders."""
        env = env_ctx.get()
        PurchaseOrder = get_model("PurchaseOrder")

        purchases = await PurchaseOrder.filter(sale_order=self.id).all()
        purchase_ids = [p.id for p in purchases]

        if not purchase_ids:
            return

        return await get_action(
            model="PurchaseOrder",
            global_filter=f"Q(id__in={purchase_ids})",
        )


class SaleOrderLineSalePurchase(Model):
    """Extension of SaleOrderLine for dropship linking."""

    __inherit__ = "SaleOrderLine"

    # Link to auto-created PO line (for dropship)
    purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="sale_lines",
        description="Purchase Line",
        on_delete="SET NULL",
        hint="Auto-created purchase order line (dropship)",
    )
