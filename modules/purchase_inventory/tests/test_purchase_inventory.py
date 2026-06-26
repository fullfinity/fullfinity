"""
Tests for Purchase-Inventory bridging module.

Tests receipt creation from confirmed purchase orders, qty_received tracking
from validated transfers, receipt status computation, and cancellation cascades.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module purchase_inventory
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestReceiptCreation(TestCase):
    """Test that confirming a purchase order creates inbound transfers."""

    async def _create_storable_product(self, name="PO Test Product"):
        """Helper to create a storable product with a variant."""
        Product = get_model("Product")
        product = await Product.create(
            name=name,
            product_type="Storable",
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return product, variant

    async def _create_service_product(self, name="PO Test Service"):
        """Helper to create a service product with a variant."""
        Product = get_model("Product")
        product = await Product.create(
            name=name,
            product_type="Service",
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return product, variant

    async def test_confirm_creates_inbound_transfer(self):
        """Test that confirming a PO with storable products creates a receipt transfer."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        Contact = get_model("Contact")

        _, variant = await self._create_storable_product("Receipt Widget")
        if not variant:
            self.skipTest("product variant not found")

        vendor = await Contact.create(name="Receipt Test Vendor", is_vendor=True)
        po = await PurchaseOrder.create(vendor=vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test Line",
            product_variant=variant.id,
            quantity=10,
            unit_price=8.0,
        )

        await po.action_confirm()

        transfers = await Transfer.filter(origin=po.name).all()
        self.assertGreaterEqual(len(transfers), 1)

    async def test_confirm_service_product_no_receipt(self):
        """Test that service products do not generate receipt transfers."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        Contact = get_model("Contact")

        _, service_variant = await self._create_service_product("Service No Receipt")
        if not service_variant:
            self.skipTest("service product variant not found")

        vendor = await Contact.create(name="Service Vendor", is_vendor=True)
        po = await PurchaseOrder.create(vendor=vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test Line",
            product_variant=service_variant.id,
            quantity=1,
            unit_price=200.0,
        )

        await po.action_confirm()

        transfers = await Transfer.filter(origin=po.name).all()
        self.assertEqual(len(transfers), 0)

    async def test_cancel_order_cancels_receipt(self):
        """Test that cancelling a PO cancels associated receipt transfers."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        Contact = get_model("Contact")

        _, variant = await self._create_storable_product("Cancel Receipt Widget")
        if not variant:
            self.skipTest("product variant not found")

        vendor = await Contact.create(name="Cancel Receipt Vendor", is_vendor=True)
        po = await PurchaseOrder.create(vendor=vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test Line",
            product_variant=variant.id,
            quantity=5,
            unit_price=12.0,
        )

        await po.action_confirm()
        await po.action_cancel()

        # All non-done transfers should be cancelled
        active_transfers = await Transfer.filter(origin=po.name, state__nin=["Cancelled"]).all()
        self.assertEqual(len(active_transfers), 0)


class TestReceiptStatus(TestCase):
    """Test receipt_status computed field on purchase orders."""

    async def test_receipt_status_nothing_to_receive_for_services(self):
        """Test that an all-service PO has 'Nothing to Receive' receipt status."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Product = get_model("Product")
        Contact = get_model("Contact")

        product = await Product.create(name="Service Status", product_type="Service")
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        vendor = await Contact.create(name="Service Status Vendor", is_vendor=True)
        po = await PurchaseOrder.create(vendor=vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test Line",
            product_variant=variant.id,
            quantity=1,
            unit_price=50.0,
        )

        await po.action_confirm()

        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertEqual(po.receipt_status, "Nothing to Receive")

    async def test_receipt_status_to_receive_after_confirm(self):
        """Test that confirmed PO with storable products shows 'To Receive'."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Product = get_model("Product")
        Contact = get_model("Contact")

        product = await Product.create(name="To Receive Status", product_type="Storable")
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        vendor = await Contact.create(name="To Receive Vendor", is_vendor=True)
        po = await PurchaseOrder.create(vendor=vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test Line",
            product_variant=variant.id,
            quantity=10,
            unit_price=5.0,
        )

        await po.action_confirm()

        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertEqual(po.receipt_status, "To Receive")

    async def test_action_mark_done_blocked_until_fully_received(self):
        """Test that action_mark_done fails when receipt is pending."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Product = get_model("Product")
        Contact = get_model("Contact")

        product = await Product.create(name="Block Done PO", product_type="Storable")
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        vendor = await Contact.create(name="Block Done PO Vendor", is_vendor=True)
        po = await PurchaseOrder.create(vendor=vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test Line",
            product_variant=variant.id,
            quantity=5,
            unit_price=10.0,
        )

        await po.action_confirm()

        with self.assertRaises(UserError):
            await po.action_mark_done()


class TestQtyReceivedTracking(TestCase):
    """Test qty_received computation from transfer line done_qty."""

    async def test_qty_received_default_zero(self):
        """Test that qty_received starts at 0 for a new PO line."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Product = get_model("Product")
        Contact = get_model("Contact")

        product = await Product.create(name="Zero Received Widget", product_type="Storable")
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        vendor = await Contact.create(name="Zero Received Vendor", is_vendor=True)
        po = await PurchaseOrder.create(vendor=vendor.id)
        line = await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test Line",
            product_variant=variant.id,
            quantity=10,
            unit_price=5.0,
        )

        self.assertAlmostEqual(float(line.qty_received or 0), 0.0, places=2)

    async def test_receipts_count_computed(self):
        """Test that receipts_count reflects related transfers."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Product = get_model("Product")
        Contact = get_model("Contact")

        product = await Product.create(name="Count Receipt Widget", product_type="Storable")
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        vendor = await Contact.create(name="Count Receipt Vendor", is_vendor=True)
        po = await PurchaseOrder.create(vendor=vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test Line",
            product_variant=variant.id,
            quantity=5,
            unit_price=10.0,
        )

        await po.action_confirm()

        po = await PurchaseOrder.filter(id=po.id).first()
        await po.compute_receipts_count()
        self.assertGreaterEqual(po.receipts_count, 1)


class TestOnOrderBuyProcurement(TestCase):
    """Test On Order + Buy procurement creates purchase orders from demand."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")
        Contact = get_model("Contact")

        self.company = await Company.create(name="OnOrder Buy Co")

        self.stock_loc = await Location.create(name="OOB Stock", location_type="Storage")
        self.customer_loc = await Location.create(name="OOB Customer", location_type="Customer")

        self.warehouse = await Warehouse.create(
            name="OOB Warehouse",
            code="OOB-WH",
            company=self.company,
        )

        self.outbound_tt = await TransferType.create(
            name="OOB Deliveries",
            code="OOB-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_loc,
            default_dest_location=self.customer_loc,
            reservation_policy="None",
        )

        self.vendor = await Contact.create(name="OOB Test Vendor", is_vendor=True)

        # The "On Order" supply-route validation fires at save, so set up the Buy supply
        # route first: create the product To-Stock, link the route, then switch it to
        # On Order (when the validation can see an active Supply route).
        self.buy_route = await Route.create(
            name="Buy Route",
            code="OOB-BUY",
            route_type="Supply",
            applies_to_product=True,
        )

        self.product = await Product.create(
            name="OOB Product",
            product_type="Storable",
            track_inventory=True,
            procurement_trigger="To Stock",
            cost_price=50.0,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Set the supply route to exactly this one via the M2M write API (R = replace,
        # not L = add) so the product's cached `routes` stays consistent for later reads
        # (e.g. procurement). Replace, because new products now default to the system Buy
        # route — linking would leave it carrying two supply routes and double-procure.
        await self.product.update(routes=[["R", [self.buy_route.id]]])

        await self.product.update(procurement_trigger="On Order")

        # Create vendor pricelist entry
        ProductVendor = get_model("ProductVendor")
        self.vendor_entry = await ProductVendor.create(
            vendor=self.vendor,
            product=self.product,
            price=75.0,
            min_qty=1,
        )

    async def _create_buy_step(self, auto_confirm=False):
        """Create a Buy route step."""
        RouteStep = get_model("RouteStep")
        return await RouteStep.create(
            route=self.buy_route,
            sequence=10,
            name="Buy Step",
            action="Buy",
            auto_confirm=auto_confirm,
        )

    async def _create_and_confirm_delivery(self, qty=5):
        """Create an outbound transfer and confirm it."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.outbound_tt,
            warehouse=self.warehouse,
            source_location=self.stock_loc,
            dest_location=self.customer_loc,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=qty,
        )

        await transfer.action_confirm()
        return transfer

    async def test_on_order_buy_creates_po(self):
        """On Order + Buy + vendor pricelist should create a PO with correct price."""
        PurchaseOrder = get_model("PurchaseOrder")

        await self._create_buy_step()
        transfer = await self._create_and_confirm_delivery(qty=10)

        # A PO should have been created with this transfer as origin
        Transfer = get_model("Transfer")
        transfer = await Transfer.filter(id=transfer.id).first()
        pos = await PurchaseOrder.filter(origin=transfer.name).all()
        self.assertEqual(len(pos), 1)

        po = pos[0]
        await po.fetch_related("lines")
        self.assertEqual(len(po.lines), 1)
        self.assertEqual(po.lines[0].quantity, 10)
        # Price should come from vendor pricelist (75.0), not cost_price (50.0)
        self.assertEqual(po.lines[0].unit_price, 75.0)

    async def test_on_order_buy_no_vendor_raises(self):
        """On Order + Buy without any vendor should raise UserError."""
        # Remove vendor pricelist entry
        await self.vendor_entry.delete()

        await self._create_buy_step()

        with self.assertRaises(UserError) as ctx:
            await self._create_and_confirm_delivery()

        self.assertIn("no vendor", str(ctx.exception))

    async def test_on_order_buy_auto_confirms_po(self):
        """When route step has auto_confirm=True, the PO should be auto-confirmed."""
        PurchaseOrder = get_model("PurchaseOrder")

        await self._create_buy_step(auto_confirm=True)
        transfer = await self._create_and_confirm_delivery(qty=5)

        Transfer = get_model("Transfer")
        transfer = await Transfer.filter(id=transfer.id).first()
        pos = await PurchaseOrder.filter(origin=transfer.name).all()
        self.assertEqual(len(pos), 1)

        po = pos[0]
        self.assertEqual(po.state, "Purchase Order")

    async def test_replenishment_buy_creates_po(self):
        """A Buy replenishment rule below its minimum creates a PO via the Supply route.

        This is the purchase-replenishment path end-to-end: the rule detects stock
        below minimum, dispatches through the product's Buy Supply route, and the
        bridge turns that demand into a purchase order at the vendor's price.
        """
        PurchaseOrder = get_model("PurchaseOrder")
        ReplenishmentRule = get_model("ReplenishmentRule")

        await self._create_buy_step()

        # No stock at the monitored location (0) < minimum (10) → needs replenishment;
        # suggested qty fills up to the maximum (50).
        rule = await ReplenishmentRule.create(
            product_variant=self.variant,
            location=self.stock_loc,
            warehouse=self.warehouse,
            minimum_qty=10,
            maximum_qty=50,
            replenish_method="Buy",
        )

        await rule.action_run_replenishment()

        pos = await PurchaseOrder.filter(vendor=self.vendor.id).all()
        self.assertEqual(len(pos), 1)

        po = pos[0]
        await po.fetch_related("lines")
        self.assertEqual(len(po.lines), 1)
        self.assertEqual(po.lines[0].quantity, 50)
        # Price comes from the vendor pricelist (75.0), not cost_price (50.0).
        self.assertEqual(po.lines[0].unit_price, 75.0)
