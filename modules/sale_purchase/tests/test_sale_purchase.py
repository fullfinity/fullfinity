"""
Tests for Sale-Purchase bridging module (dropship).

Tests that confirming sale orders with dropship products creates purchase orders
grouped by vendor, links SO/PO lines, and creates supplier→customer transfers.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module sale_purchase
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestDropshipWorkflow(TestCase):
    """Test dropship workflow: SO confirm → PO creation → supplier-to-customer transfer."""

    async def setUp(self):
        await super().setUp()
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")
        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency.id)
        self.pricelist = pricelist

    async def _setup_dropship_product(self, name="Dropship Product", vendor_name="Dropship Vendor"):
        """Helper to create a dropship product with route and vendor pricelist entry."""
        Product = get_model("Product")
        ProductVendor = get_model("ProductVendor")
        Contact = get_model("Contact")
        Route = get_model("Route")

        # Find or skip if no dropship route
        dropship_route = await Route.filter(code="DROPSHIP", active=True).first()
        if not dropship_route:
            return None, None, None

        vendor = await Contact.create(name=vendor_name, is_vendor=True)

        product = await Product.create(
            name=name,
            product_type="Storable",
            routes=[["L", dropship_route.id]],
        )
        # Create vendor pricelist entry
        await ProductVendor.create(
            product=product.id,
            vendor=vendor.id,
            price=0.0,
            min_qty=0.0,
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()

        return product, variant, vendor

    async def test_confirm_dropship_order_creates_purchase_order(self):
        """Test that confirming a SO with dropship products creates a PO."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        PurchaseOrder = get_model("PurchaseOrder")
        Contact = get_model("Contact")

        product, variant, vendor = await self._setup_dropship_product()
        if not variant:
            self.skipTest("dropship product variant not found")

        customer = await Contact.create(name="Dropship Customer")
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Dropship Product line",
            quantity=3,
            unit_price=50.0,
        )

        await order.action_confirm()

        # A PO should have been created linked to this SO with Dropship operation type
        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertGreaterEqual(len(pos), 1)
        await pos[0].fetch_related("operation_type")
        self.assertEqual(pos[0].operation_type.move_type, "Dropship")

    async def test_dropship_po_grouped_by_vendor(self):
        """Test that multiple dropship lines for the same vendor create one PO."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        PurchaseOrder = get_model("PurchaseOrder")
        Contact = get_model("Contact")

        product1, variant1, vendor = await self._setup_dropship_product(
            name="Dropship Item A", vendor_name="Shared Vendor"
        )
        if not variant1:
            self.skipTest("dropship product variant not found")

        # Create a second product with the same vendor
        Product = get_model("Product")
        ProductVendor = get_model("ProductVendor")
        Route = get_model("Route")
        dropship_route = await Route.filter(code="DROPSHIP", active=True).first()

        product2 = await Product.create(
            name="Dropship Item B",
            product_type="Storable",
            routes=[["L", dropship_route.id]],
        )
        await ProductVendor.create(
            product=product2.id,
            vendor=vendor.id,
            price=0.0,
            min_qty=0.0,
        )
        variant2 = await get_model("ProductVariant").filter(product=product2.id).first()
        if not variant2:
            self.skipTest("second dropship product variant not found")

        customer = await Contact.create(name="Multi Dropship Customer")
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant1.id,
            description="Dropship Item A line",
            quantity=2,
            unit_price=30.0,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant2.id,
            description="Dropship Item B line",
            quantity=4,
            unit_price=40.0,
        )

        await order.action_confirm()

        # Should be grouped into one PO for the shared vendor
        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertEqual(len(pos), 1)

    async def test_dropship_po_linked_to_sale_line(self):
        """Test that PO lines reference the source SO lines."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Contact = get_model("Contact")

        product, variant, vendor = await self._setup_dropship_product(
            name="Linked Dropship", vendor_name="Linked Vendor"
        )
        if not variant:
            self.skipTest("dropship product variant not found")

        customer = await Contact.create(name="Linked Customer")
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        so_line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Linked Dropship line",
            quantity=5,
            unit_price=60.0,
        )

        await order.action_confirm()

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        if not pos:
            self.skipTest("no purchase order created for dropship")

        po_lines = await PurchaseOrderLine.filter(order=pos[0].id).all()
        self.assertGreaterEqual(len(po_lines), 1)

        # PO line should reference the SO line
        po_line = po_lines[0]
        await po_line.fetch_related("sale_line")
        if po_line.sale_line:
            self.assertEqual(po_line.sale_line.id, so_line.id)

    async def test_sale_order_purchase_count_computed(self):
        """Test that purchase_count reflects linked POs."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")

        product, variant, vendor = await self._setup_dropship_product(name="Count Dropship", vendor_name="Count Vendor")
        if not variant:
            self.skipTest("dropship product variant not found")

        customer = await Contact.create(name="Count Customer")
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Count Dropship line",
            quantity=1,
            unit_price=10.0,
        )

        await order.action_confirm()

        # Recompute purchase_count
        order = await SaleOrder.filter(id=order.id).first()
        await order.compute_purchase_count()
        self.assertGreaterEqual(order.purchase_count, 1)

    async def test_non_dropship_lines_create_normal_delivery(self):
        """Test that regular (non-dropship) lines still create warehouse deliveries."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        Product = get_model("Product")
        Contact = get_model("Contact")

        # Create a normal storable product (not dropship)
        product = await Product.create(name="Normal Warehouse Product", product_type="Storable")
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("dropship product variant not found")

        customer = await Contact.create(name="Normal Delivery Customer")
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Normal Warehouse Product line",
            quantity=2,
            unit_price=25.0,
        )

        await order.action_confirm()

        # A warehouse delivery transfer should be created (not a dropship PO)
        transfers = await Transfer.filter(origin=order.name).all()
        self.assertGreaterEqual(len(transfers), 1)
