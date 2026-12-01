# SPDX-License-Identifier: Apache-2.0
"""
Tests for Purchase-Inventory bridging module.

Tests receipt creation from confirmed purchase orders, qty_received tracking
from validated transfers, receipt status computation, and cancellation cascades.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module purchase_inventory
"""

import uuid

from fullfinity.engine.testing import TestCase, summary_rows
from fullfinity.engine.base import get_model, UserError


class TestReceiptCreation(TestCase):
    """Test that confirming a purchase order creates inbound transfers."""

    async def _create_storable_product(self, name="PO Test Product"):
        """Helper to create a storable product with a variant."""
        Product = get_model("Product")
        product = await Product.create(
            name=name,
            track_inventory=True,
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return product, variant

    async def _create_service_product(self, name="PO Test Service"):
        """Helper to create a service product with a variant."""
        Product = get_model("Product")
        product = await Product.create(
            name=name,
            track_inventory=False,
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

        product = await Product.create(name="Service Status", track_inventory=False)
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

        product = await Product.create(name="To Receive Status", track_inventory=True)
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

        product = await Product.create(name="Block Done PO", track_inventory=True)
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

        product = await Product.create(name="Zero Received Widget", track_inventory=True)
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

        product = await Product.create(name="Count Receipt Widget", track_inventory=True)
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
    """Test On Demand + Buy procurement creates purchase orders from demand."""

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

        # The "On Demand" supply-route validation fires at save, so set up the Buy supply
        # route first: create the product To-Stock, link the route, then switch it to
        # On Demand (when the validation can see an active Supply route).
        self.buy_route = await Route.create(
            name="Buy Route",
            code="OOB-BUY",
            route_type="Supply",
            applies_to_product=True,
        )

        self.product = await Product.create(
            name="OOB Product",
            track_inventory=True,
            procurement_trigger="To Stock",
            cost_price=50.0,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Set the supply route to exactly this one via the M2M write API (R = replace,
        # not L = add) so the product's cached `routes` stays consistent for later reads
        # (e.g. procurement). Replace, because new products now default to the system Buy
        # route — linking would leave it carrying two supply routes and double-procure.
        await self.product.update(routes=[["set", [self.buy_route.id]]])

        # Create the actionable Buy step BEFORE switching to On Demand: the On-Demand
        # validation now requires the Supply route to have a procuring (non-Pull/Push)
        # step. Tests tune its auto_confirm via _create_buy_step.
        self.buy_step = await RouteStep.create(
            route=self.buy_route,
            sequence=10,
            name="Buy Step",
            action="Buy",
            auto_confirm=False,
        )

        await self.product.update(procurement_trigger="On Demand")

        # Create vendor pricelist entry
        ProductVendor = get_model("ProductVendor")
        self.vendor_entry = await ProductVendor.create(
            vendor=self.vendor,
            product=self.product,
            price=75.0,
            min_qty=1,
        )

    async def _create_buy_step(self, auto_confirm=False):
        """Configure the Buy step created in setUp (per-test auto_confirm)."""
        await self.buy_step.update(auto_confirm=auto_confirm)
        return self.buy_step

    async def _create_and_confirm_delivery(self, qty=5, origin="SO-TEST-0001", description=None):
        """Create an outbound transfer (carrying a source document) and confirm it."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.outbound_tt,
            warehouse=self.warehouse,
            source_location=self.stock_loc,
            dest_location=self.customer_loc,
            origin=origin,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=qty,
            description=description,
        )

        await transfer.action_confirm()
        return transfer

    async def test_procured_po_line_reads_like_a_typed_one(self):
        """A PO the system raises must describe the goods the way a buyer's would.

        It used to write a bare `product.name`, so the identical line typed by hand and
        raised by procurement went to the vendor differently — the procured one losing the
        SKU, the variant's attributes and the purchase description.
        """
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        await self._create_buy_step()
        transfer = await self._create_and_confirm_delivery(qty=4)

        po = (await get_model("PurchaseOrder").filter(origin=transfer.origin).all())[0]
        await po.fetch_related("lines")
        expected = await PurchaseOrderLine.compose_description(self.variant, self.vendor_entry)
        self.assertEqual(po.lines[0].description, expected)

    async def test_purchase_order_prints_the_pack(self):
        """The pack has to reach the VENDOR too — a unit count on the order is how you get
        loose pieces back. The block lives in this bridge's report extension, because
        `packaging` is a field the bridge adds; a purchase-only install has none."""
        from fullfinity.engine.reports import generate_pdf_bytes

        from fullfinity.engine.middleware import set_param

        await set_param("inventory_use_packaging", "true")
        admin = await self.ensure_admin_user()
        if not admin.default_company:
            company = await get_model("Company").filter().first()
            if company:
                await admin.update(default_company=company.id)
        self.act_as(admin)

        packaging = await get_model("ProductPackaging").create(
            name="Pallet of 48", product=self.product.id, qty=48.0
        )
        po = await get_model("PurchaseOrder").create(vendor=self.vendor.id)
        await get_model("PurchaseOrderLine").create(
            order=po.id,
            display_type="Product",
            product_variant=self.variant.id,
            description="OOB Product",
            quantity=96,
            unit_price=50.0,
            packaging=packaging.id,
            packaging_qty=2,
        )

        report = await get_model("ReportAction").filter(identifier="purchase_order_print").first()
        html, _f, _m = await generate_pdf_bytes(
            report_id=report.id, model="PurchaseOrder", instance_ids=[po.id], force_html=True
        )
        self.assertIn("Pallet of 48", html.decode())

    async def test_procured_po_line_appends_the_demand_wording(self):
        """A spec on the demand reaches the vendor — APPENDED, never substituted.

        The instruction says how to finish the goods; it does not say which of our products
        they are. Handing it over on its own left the vendor a line with no SKU, no product
        name and no purchase description.
        """
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        await self._create_buy_step()
        transfer = await self._create_and_confirm_delivery(
            qty=4, description="ENGRAVED: Happy Birthday Bob"
        )

        po = (await get_model("PurchaseOrder").filter(origin=transfer.origin).all())[0]
        await po.fetch_related("lines")
        base = await PurchaseOrderLine.compose_description(self.variant, self.vendor_entry)
        self.assertEqual(
            po.lines[0].description, f"{base}\nENGRAVED: Happy Birthday Bob"
        )

    async def test_on_order_buy_creates_po(self):
        """On Demand + Buy + vendor pricelist should create a PO with correct price."""
        PurchaseOrder = get_model("PurchaseOrder")

        await self._create_buy_step()
        transfer = await self._create_and_confirm_delivery(qty=10)

        # The PO carries the demand's real Source Document (the SO), never the
        # internal delivery transfer's own name.
        Transfer = get_model("Transfer")
        transfer = await Transfer.filter(id=transfer.id).first()
        pos = await PurchaseOrder.filter(origin=transfer.origin).all()
        self.assertEqual(len(pos), 1)
        self.assertNotEqual(pos[0].origin, transfer.name)

        po = pos[0]
        await po.fetch_related("lines")
        self.assertEqual(len(po.lines), 1)
        self.assertEqual(po.lines[0].quantity, 10)
        # Price should come from vendor pricelist (75.0), not cost_price (50.0)
        self.assertEqual(po.lines[0].unit_price, 75.0)

    async def test_backorder_does_not_order_the_same_units_twice(self):
        """A backorder inherits its parent's supply — it must not raise its own.

        The remainder of a partly-delivered order is demand that was already announced
        and already purchased when the parent was confirmed. Confirming the backorder
        as if it were fresh demand procured it a second time: a delivery of 10 that
        shipped 4 left 16 units on order against an order for 10.
        """
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        StockLevel = get_model("StockLevel")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        await self._create_buy_step()
        # Enough on hand to part-fill the order, so a partial validation is possible.
        await StockLevel.update_quantity(
            product_variant=self.variant, location=self.stock_loc, quantity_change=4
        )
        transfer = await self._create_and_confirm_delivery(qty=10)

        async def total_on_order():
            total = 0.0
            for po in await PurchaseOrder.filter().all():
                for pol in await PurchaseOrderLine.filter(order=po.id).all():
                    await pol.fetch_related("product_variant")
                    if pol.product_variant and pol.product_variant.id == self.variant.id:
                        total += pol.quantity or 0
            return total

        self.assertAlmostEqual(await total_on_order(), 10.0, places=2)

        # Deliver 4 of 10; the balance becomes an auto-confirmed backorder.
        for line in await TransferLine.filter(transfer=transfer.id).order_by("id ASC").all():
            await line.update(done_qty=4)
            break
        transfer = await Transfer.filter(id=transfer.id).first()
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()

        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder, "the undelivered balance should become a backorder")
        self.assertAlmostEqual(
            await total_on_order(), 10.0, places=2,
            msg="the backorder's units were already on order — it must not buy them again",
        )

    async def test_on_order_buy_origin_less_demand_has_blank_source(self):
        """A demand transfer with no source document yields a PO with a blank
        Source Document — never the transfer's own internal `WH-OUT/…` name."""
        PurchaseOrder = get_model("PurchaseOrder")

        await self._create_buy_step()
        transfer = await self._create_and_confirm_delivery(qty=4, origin=None)

        po = await PurchaseOrder.filter(vendor=self.vendor).first()
        self.assertIsNotNone(po)
        self.assertFalse(po.origin)
        self.assertNotEqual(po.origin, transfer.name)

    async def test_on_order_buy_no_vendor_raises(self):
        """On Demand + Buy without any vendor should raise UserError."""
        # Remove vendor pricelist entry
        await self.vendor_entry.delete()

        await self._create_buy_step()

        with self.assertRaises(UserError) as ctx:
            await self._create_and_confirm_delivery()

        self.assertIn("no vendor", str(ctx.exception))

    async def test_on_order_buy_below_vendor_minimum_still_drafts_the_rfq(self):
        """Demand under the vendor's minimum drafts the RFQ; it does not block the demand.

        Asking a vendor whose list starts at 50 for 5 is a normal question to put to them.
        Refusing at procurement time refused the salesperson confirming the customer order,
        who can neither renegotiate the vendor line nor decide to buy more — and told them
        to add the vendor that was already configured. The commitment is gated on the PO.
        """
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        await self.vendor_entry.update(min_qty=50)
        await self._create_buy_step()

        await self._create_and_confirm_delivery(qty=5)

        po = await PurchaseOrder.filter(vendor=self.vendor).first()
        self.assertIsNotNone(po, "the RFQ should still be raised, for the buyer to resolve")
        self.assertEqual(po.state, "RFQ")
        line = await PurchaseOrderLine.filter(order=po.id, display_type="Product").first()
        self.assertAlmostEqual(
            line.quantity, 5.0, places=2,
            msg="the RFQ asks for what is needed — the minimum is not silently bought",
        )

    async def test_confirming_a_po_below_the_vendor_minimum_is_refused(self):
        """Confirming is the commitment, so that is where the vendor's terms bind — and the
        message names the minimum rather than claiming there is no vendor."""
        PurchaseOrder = get_model("PurchaseOrder")

        await self.vendor_entry.update(min_qty=50)
        await self._create_buy_step()
        await self._create_and_confirm_delivery(qty=5)

        po = await PurchaseOrder.filter(vendor=self.vendor).first()
        with self.assertRaises(UserError) as ctx:
            await po.action_confirm()

        message = str(ctx.exception)
        self.assertNotIn("no vendor", message)
        self.assertIn("minimum 50", message)
        self.assertIn("5 ordered", message)

        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertEqual(po.state, "RFQ", "a refused confirmation must not advance the state")

    async def test_auto_confirm_below_the_minimum_leaves_an_rfq_not_an_error(self):
        """Auto-Confirm runs inside the sale confirmation that raised the demand, so a
        vendor minimum must not raise out of it and refuse the customer's order. The RFQ
        stays standing for the buyer, which is where orders wanting attention already sit."""
        PurchaseOrder = get_model("PurchaseOrder")

        await self.vendor_entry.update(min_qty=50)
        await self._create_buy_step(auto_confirm=True)

        await self._create_and_confirm_delivery(qty=5)

        po = await PurchaseOrder.filter(vendor=self.vendor).first()
        self.assertIsNotNone(po)
        self.assertEqual(po.state, "RFQ", "auto-confirm defers, it does not commit or raise")

    async def test_po_at_the_vendor_minimum_confirms(self):
        """The gate binds below the minimum only — at it, the order goes through."""
        PurchaseOrder = get_model("PurchaseOrder")

        await self.vendor_entry.update(min_qty=50)
        await self._create_buy_step()
        await self._create_and_confirm_delivery(qty=50)

        po = await PurchaseOrder.filter(vendor=self.vendor).first()
        await po.action_confirm()
        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertEqual(po.state, "Purchase Order")

    async def test_on_order_buy_auto_confirms_po(self):
        """When route step has auto_confirm=True, the PO should be auto-confirmed."""
        PurchaseOrder = get_model("PurchaseOrder")

        await self._create_buy_step(auto_confirm=True)
        transfer = await self._create_and_confirm_delivery(qty=5)

        Transfer = get_model("Transfer")
        transfer = await Transfer.filter(id=transfer.id).first()
        pos = await PurchaseOrder.filter(origin=transfer.origin).all()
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


    async def test_replenishment_does_not_reorder_what_an_rfq_already_covers(self):
        """The draft purchase order is stock on its way — the next run must count it.

        On-hand sizing made the daily job order the shortfall again on every run while the
        RFQ waited for a buyer, each run adding its quantity onto the same draft line
        (50, then 100, then 150 …).
        """
        PurchaseOrder = get_model("PurchaseOrder")
        ReplenishmentRule = get_model("ReplenishmentRule")

        await self._create_buy_step()
        # The warehouse's own stock location — where goods bought for it end up.
        await self.warehouse.fetch_related("location_stock")
        rule = await ReplenishmentRule.create(
            product_variant=self.variant,
            location=self.warehouse.location_stock,
            warehouse=self.warehouse,
            minimum_qty=10,
            maximum_qty=50,
        )
        self.assertEqual(rule.replenish_method, "Buy", "with Purchasing installed a rule buys")

        await rule.action_run_replenishment()
        await ReplenishmentRule.run_scheduled_replenishment()
        await ReplenishmentRule.run_scheduled_replenishment()

        pos = await PurchaseOrder.filter(vendor=self.vendor.id).all()
        self.assertEqual(len(pos), 1)
        await pos[0].fetch_related("lines")
        self.assertEqual(pos[0].lines[0].quantity, 50, "the RFQ was ordered again on top of itself")

        rule = await ReplenishmentRule.filter(id=rule.id).first()
        await rule.compute_suggested_qty()
        self.assertEqual(rule.forecasted_qty, 50)
        self.assertFalse(rule.replenishment_issue)

    async def test_a_buy_replenishment_leaves_no_draft_transfer_behind(self):
        """A Buy run leaves the RFQ it raised — and nothing else.

        The run hands the Buy handler its context through a carrier transfer; it used to be
        left in Draft for good, one per run, an internal transfer that would never move
        anything cluttering the transfer lists.
        """
        PurchaseOrder = get_model("PurchaseOrder")
        ReplenishmentRule = get_model("ReplenishmentRule")
        Transfer = get_model("Transfer")

        await self._create_buy_step()
        await self.warehouse.fetch_related("location_stock")
        rule = await ReplenishmentRule.create(
            product_variant=self.variant,
            location=self.warehouse.location_stock,
            warehouse=self.warehouse,
            minimum_qty=10,
            maximum_qty=50,
            replenish_method="Buy",
        )
        await self.variant.get_display_name()
        origin = f"Replenishment for {self.variant.display_name}"

        await rule.action_run_replenishment()

        pos = await PurchaseOrder.filter(vendor=self.vendor.id).all()
        self.assertEqual(len(pos), 1, "the RFQ is still raised")
        self.assertIn(origin, pos[0].origin or "", "the RFQ still names the replenishment it serves")
        leftovers = await Transfer.filter(origin=origin).all()
        self.assertEqual(len(leftovers), 0, "the run left a Draft transfer that will never move stock")


class TestVendorReturnRestockAndNetting(TestCase):
    """End-to-end: receive real stock, return some to the vendor, confirm netting.

    Proves the signed compute_qty_received (inbound receipt +, outbound return -)
    and the purchase_inventory _restock override (which creates the outbound
    return transfer) work together: a confirmed, shipped vendor return nets
    received down on one ledger.
    """

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")
        Contact = get_model("Contact")

        self.company = await Company.create(name="Vendor Return Co")
        self.stock_location = await Location.create(name="VR Stock", location_type="Storage")
        self.vendor_location = await Location.create(name="VR Vendor", location_type="Supplier")
        self.warehouse = await Warehouse.create(name="VR WH", code="VRW", company=self.company)
        self.receipt_type = await TransferType.create(
            name="VR Receipts", code="VRT-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse, default_source_location=self.vendor_location,
            default_dest_location=self.stock_location,
        )
        self.return_type = await TransferType.create(
            name="VR Returns", code="VRT-OUT", direction="Outbound", move_type="Delivery",
            warehouse=self.warehouse, default_source_location=self.stock_location,
            default_dest_location=self.vendor_location, reservation_policy="Partial",
        )
        self.product = await Product.create(name="VR Product", track_inventory=True, tracking="None")
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.vendor = await Contact.create(name="VR Vendor Co", is_vendor=True)

    async def _validate_transfer(self, transfer):
        TransferLine = get_model("TransferLine")
        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

    async def test_vendor_return_nets_received_qty(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        PurchaseReturn = get_model("PurchaseReturn")
        Transfer = get_model("Transfer")

        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="VR Widget",
            product_variant=self.variant.id, quantity=10, unit_price=8.0,
        )
        await po.action_confirm()

        # Validate the auto-created receipt: received becomes 10 (auto-synced).
        receipt = await Transfer.filter(origin=po.name).first()
        self.assertIsNotNone(receipt)
        await self._validate_transfer(receipt)
        line = await PurchaseOrderLine.filter(order=po.id, display_type="Product").first()
        self.assertAlmostEqual(float(line.qty_received or 0), 10.0, places=2)

        # Raise a vendor return for 3, confirm it (creates the outbound transfer).
        await po._create_return_draft()
        ret = await PurchaseReturn.filter(purchase_order=po).prefetch_related("lines").first()
        rline = [l for l in ret.lines if l.quantity][0]
        await rline.update(quantity=3)
        await ret.action_confirm()

        # Unbilled return → no debit note, just nets received.
        ret = await PurchaseReturn.filter(id=ret.id).first()
        self.assertEqual(ret.state, "Done")
        self.assertIsNone(ret.debit_note_id)

        return_transfer = await Transfer.filter(origin__startswith=f"Return {ret.name} ", company=ret.company_id).first()
        self.assertIsNotNone(return_transfer)
        await self._validate_transfer(return_transfer)
        line = await PurchaseOrderLine.filter(id=line.id).first()
        self.assertAlmostEqual(float(line.qty_received or 0), 7.0, places=2)

    async def _received_purchase_order(self):
        """A confirmed PO with its auto-receipt validated (received = 10)."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")

        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="VR Widget",
            product_variant=self.variant.id, quantity=10, unit_price=8.0,
        )
        await po.action_confirm()
        receipt = await Transfer.filter(origin=po.name).first()
        await self._validate_transfer(receipt)
        return po, receipt

    async def _summary(self, line):
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        fresh = await PurchaseOrderLine.filter(id=line.id).first()
        await fresh.hydrate_calculated_fields(only_fields={"fulfillment_summary"})
        return fresh.fulfillment_summary

    async def test_fulfillment_summary_leads_with_receipt(self):
        """With inventory the line's indicator headlines receipts, with billing as the
        second axis — the inventory bridge's redeclaration wins over the base
        billing-only payload, and a fully received but unbilled line is blue, not green."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")

        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        line = await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="VR Widget",
            product_variant=self.variant.id, quantity=10, unit_price=8.0,
        )
        # Nothing to report until the vendor has the order.
        self.assertIsNone(await self._summary(line))

        await po.action_confirm()
        summary = await self._summary(line)
        self.assertEqual(summary["status"], "Nothing Received")
        self.assertEqual(summary["color"], "gray")
        rows = summary_rows(summary)
        self.assertAlmostEqual(float(rows["Ordered"]), 10.0, places=2)
        self.assertAlmostEqual(float(rows["To receive"]), 10.0, places=2)
        self.assertAlmostEqual(float(rows["To bill"]), 10.0, places=2)

        # Receive part of it: the headline moves to partial, the popover keeps the
        # billing axis (still nothing billed).
        receipt = await Transfer.filter(origin=po.name).first()
        TransferLine = get_model("TransferLine")
        for tl in await TransferLine.filter(transfer=receipt).all():
            await tl.update(done_qty=4)
        await receipt.with_ctx(skip_validate_wizard=True).action_validate()
        summary = await self._summary(line)
        self.assertEqual(summary["status"], "Partially Received")
        self.assertEqual(summary["color"], "orange")
        rows = summary_rows(summary)
        self.assertAlmostEqual(float(rows["Received"]), 4.0, places=2)
        self.assertAlmostEqual(float(rows["To receive"]), 6.0, places=2)
        self.assertAlmostEqual(float(rows["Billed"]), 0.0, places=2)

    async def test_a_line_nothing_is_received_against_keeps_the_billing_indicator(self):
        """A service — or any product that does not track inventory — never gets a receipt,
        so a receipt headline could only read "Nothing Received" however fully it was billed.
        It keeps the billing-only indicator, the same one the line has without inventory."""
        Product = get_model("Product")
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        service = await Product.create(name="Fulfillment Service", track_inventory=False)
        variant = await get_model("ProductVariant").filter(product=service.id).first()

        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        line = await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="Consulting",
            product_variant=variant.id, quantity=3, unit_price=100.0,
        )
        await po.action_confirm()
        summary = await self._summary(line)
        self.assertEqual(summary["status"], "Not Billed")
        self.assertEqual(summary["color"], "gray")
        self.assertNotIn("To receive", summary_rows(summary))

    async def test_fully_received_unbilled_line_is_blue_not_green(self):
        """Green is reserved for a line finished on BOTH axes."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        po, _ = await self._received_purchase_order()
        line = await PurchaseOrderLine.filter(order=po.id, display_type="Product").first()
        summary = await self._summary(line)
        self.assertEqual(summary["status"], "Received")
        self.assertEqual(summary["color"], "blue")
        self.assertAlmostEqual(float(summary_rows(summary)["To receive"]), 0.0, places=2)

    async def _user_in_groups(self, *group_identifiers):
        """Create a fresh user in exactly these groups and refresh the access registry
        so env.user_data resolves it (test bodies run elevated, so routing that keys on
        the user's real ACLs must read the composed registry, not a live query)."""
        User = get_model("User")
        Group = get_model("Group")
        ids = [(await Group.filter(identifier=g).first()).id for g in group_identifiers]
        user = await User.create(
            name="+".join(group_identifiers),
            email=f"acl-{uuid.uuid4().hex[:8]}@x.com",
            groups=[["link", ids]],
            # Scope to this test's company so act_as keeps it in company scope (act_as
            # narrows active_company_ids to the user's default_company; an empty selection
            # fails closed and reads of the test's records return nothing).
            default_company=self.company.id,
        )
        await type(self).env.build_caches(only_user_registry=True)
        return user

    async def test_inventory_door_routes_purchase_user_to_return(self):
        """On a PO-linked receipt, "Create Return" routes a user WITH purchase access to
        the order's own return door — the inventory screen creates nothing itself."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        PurchaseReturn = get_model("PurchaseReturn")

        po, receipt = await self._received_purchase_order()
        self.act_as(await self._user_in_groups("purchase_user_group"))

        # The purchase door opens the Return Items wizard — reached through the order and
        # gated on purchase access. Nothing is created until the user commits there.
        action = await receipt.action_create_return()
        self.assertEqual(action.get("type"), "wizard")
        self.assertEqual(action.get("model"), "PurchaseReturnWizard")
        self.assertEqual(action.get("ctx", {}).get("active_id"), po.id)
        self.assertIsNone(await PurchaseReturn.filter(purchase_order=po).first())

    async def test_inventory_door_refuses_vendor_return_for_inventory_only_user(self):
        """An inventory-only user (no Purchase access) gets a clear message pointing at
        the PO — not a raw permission error, and not a silently-created PurchaseReturn."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        PurchaseReturn = get_model("PurchaseReturn")

        po, receipt = await self._received_purchase_order()
        self.act_as(await self._user_in_groups("inventory_user_group"))

        with self.assertRaises(UserError):
            await receipt.action_create_return()
        self.assertIsNone(await PurchaseReturn.filter(purchase_order=po).first())


class TestProductBillPolicyOnReceipts(TestCase):
    """The receipt-driven half of the per-product billing policy.

    Base purchase can only ever say "ordered"; with inventory a line billed on
    "Received Quantities" — its product's policy, or failing that its order's —
    is billable for what the receipt ledger says arrived. The line's `qty_to_bill`,
    the order's `bill_status` and the Create Bill seam all read that one answer.
    """

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")
        Contact = get_model("Contact")

        self.company = await Company.create(name="Bill Policy Co")
        stock = await Location.create(name="BP Stock", location_type="Storage")
        vendor_loc = await Location.create(name="BP Vendor", location_type="Supplier")
        warehouse = await Warehouse.create(name="BP WH", code="BPW", company=self.company)
        self.receipt_type = await TransferType.create(
            name="BP Receipts", code="BPT-IN", direction="Inbound", move_type="Receipt",
            warehouse=warehouse, default_source_location=vendor_loc,
            default_dest_location=stock,
        )
        self.vendor = await Contact.create(name="BP Vendor Co", is_vendor=True)

        received = await Product.create(
            name="BP Received Product", track_inventory=True, tracking="None",
            bill_policy="Received Quantities",
        )
        self.received_variant = await ProductVariant.filter(product=received).first()
        ordered = await Product.create(
            name="BP Ordered Product", track_inventory=True, tracking="None",
            bill_policy="Ordered Quantities",
        )
        self.ordered_variant = await ProductVariant.filter(product=ordered).first()

    async def _confirmed_order(self, variant, order_policy, quantity=10):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id,
            operation_type=self.receipt_type.id, bill_policy=order_policy,
        )
        await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="BP line",
            product_variant=variant.id, quantity=quantity, unit_price=8.0,
        )
        await po.action_confirm()
        return po

    async def _receive(self, po, qty):
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        receipt = await Transfer.filter(origin=po.name).first()
        self.assertIsNotNone(receipt)
        for tline in await TransferLine.filter(transfer=receipt).all():
            await tline.update(done_qty=qty)
        await receipt.with_ctx(skip_validate_wizard=True).action_validate()

    async def _reread(self, po):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        return (
            await PurchaseOrder.filter(id=po.id).first(),
            await PurchaseOrderLine.filter(order=po.id, display_type="Product").first(),
        )

    async def test_received_product_on_ordered_order_bills_nothing_until_receipt(self):
        po = await self._confirmed_order(self.received_variant, "Ordered Quantities")
        po, line = await self._reread(po)

        self.assertEqual(await line.bill_policy(), "Received Quantities")
        self.assertAlmostEqual(float(line.qty_to_bill or 0), 0.0, places=2)
        self.assertAlmostEqual(await po._get_billable_qty(line), 0.0, places=2)
        self.assertEqual(po.bill_status, "Nothing to Bill")

        await self._receive(po, 4)
        po, line = await self._reread(po)

        self.assertAlmostEqual(float(line.qty_received or 0), 4.0, places=2)
        self.assertAlmostEqual(float(line.qty_to_bill or 0), 4.0, places=2)
        self.assertAlmostEqual(await po._get_billable_qty(line), 4.0, places=2)
        self.assertEqual(po.bill_status, "To Bill")

    async def test_ordered_product_on_received_order_is_billable_before_receipt(self):
        po = await self._confirmed_order(self.ordered_variant, "Received Quantities")
        po, line = await self._reread(po)

        self.assertEqual(await line.bill_policy(), "Ordered Quantities")
        self.assertAlmostEqual(float(line.qty_to_bill or 0), 10.0, places=2)
        self.assertEqual(po.bill_status, "To Bill")

    async def test_line_to_bill_follows_the_orders_received_policy(self):
        """The order-level policy, with no product opinion: the line's own To Bill
        used to ignore it and show the ordered quantity while the wizard billed
        the received one."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        neutral = await Product.create(name="BP Neutral Product", track_inventory=True, tracking="None")
        variant = await ProductVariant.filter(product=neutral).first()

        po = await self._confirmed_order(variant, "Received Quantities")
        po, line = await self._reread(po)
        self.assertAlmostEqual(float(line.qty_to_bill or 0), 0.0, places=2)
        self.assertEqual(po.bill_status, "Nothing to Bill")

        await self._receive(po, 10)
        po, line = await self._reread(po)
        self.assertAlmostEqual(float(line.qty_to_bill or 0), 10.0, places=2)
        self.assertEqual(po.bill_status, "To Bill")


class TestReceiptCreatesCostLayer(TestCase):
    """A confirmed PO's validated receipt records the incoming valuation layer end to
    end (PurchaseOrder.action_confirm -> receipt Transfer -> TransferMove.record ->
    CostLayer). Under Standard costing the layer is valued at the product cost, so the
    amount is deterministic. The journal-entry derivation from this layer is covered
    separately in inventory_accounting (perpetual is not installed here)."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        Company = get_model("Company")
        Contact = get_model("Contact")

        self.company = await Company.create(name="Receipt Layer Co")
        self.stock_location = await Location.create(name="RL Stock", location_type="Storage")
        self.vendor_location = await Location.create(name="RL Vendor", location_type="Supplier")
        self.warehouse = await Warehouse.create(name="RL WH", code="RLW", company=self.company)
        self.receipt_type = await TransferType.create(
            name="RL Receipts", code="RLT-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse, default_source_location=self.vendor_location,
            default_dest_location=self.stock_location,
        )
        self.category = await ProductCategory.create(name="RL Cat", costing_method="Standard")
        self.product = await Product.create(
            name="RL Product", track_inventory=True, tracking="None",
            category=self.category.id, cost_price=10.0,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.vendor = await Contact.create(name="RL Vendor Co", is_vendor=True)

    async def _validate_transfer(self, transfer):
        TransferLine = get_model("TransferLine")
        for line in await TransferLine.filter(transfer=transfer).all():
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

    async def test_confirmed_po_receipt_creates_valuation_layer(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        CostLayer = get_model("CostLayer")

        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="RL Widget",
            product_variant=self.variant.id, quantity=10, unit_price=8.0,
        )
        await po.action_confirm()
        receipt = await Transfer.filter(origin=po.name).first()
        self.assertIsNotNone(receipt)
        await self._validate_transfer(receipt)

        # Standard costing values the receipt at the product cost ($10), not the PO
        # price ($8): 10 units in at $10 -> a +10 layer worth $100.
        layer = await CostLayer.filter(
            product_variant=self.variant, move_type="Receipt", quantity__gt=0,
        ).first()
        self.assertIsNotNone(layer)
        self.assertAlmostEqual(float(layer.quantity), 10.0, places=2)
        self.assertAlmostEqual(float(layer.unit_cost), 10.0, places=2)
        self.assertAlmostEqual(float(layer.total_cost), 100.0, places=2)


class TestReceiptValuesAtPurchasePrice(TestCase):
    """A FIFO/Average receipt must be valued at the actual purchase price, not the
    product's standing cost. Regression for receipts valuing incoming stock at
    product.get_cost() (which for a fresh FIFO product is 0 / a stale layer), which
    left the PO price out of inventory valuation entirely."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Company = get_model("Company")
        Contact = get_model("Contact")

        self.company = await Company.create(name="PO Price Co")
        self.stock_location = await Location.create(name="PP Stock", location_type="Storage")
        self.vendor_location = await Location.create(name="PP Vendor", location_type="Supplier")
        self.warehouse = await Warehouse.create(name="PP WH", code="PPW", company=self.company)
        self.receipt_type = await TransferType.create(
            name="PP Receipts", code="PPT-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse, default_source_location=self.vendor_location,
            default_dest_location=self.stock_location,
        )
        self.vendor = await Contact.create(name="PP Vendor Co", is_vendor=True)

    async def _product(self, name, costing):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        category = await ProductCategory.create(name=f"{name} Cat", costing_method=costing)
        # cost_price 0 so any nonzero valuation must have come from the PO price.
        product = await Product.create(
            name=name, track_inventory=True, tracking="None",
            category=category.id, cost_price=0.0,
        )
        variant = await ProductVariant.filter(product=product).first()
        return product, variant

    async def _receive(self, variant, qty, unit_price):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="Widget",
            product_variant=variant.id, quantity=qty, unit_price=unit_price,
        )
        await po.action_confirm()
        receipt = await Transfer.filter(origin=po.name).first()
        for line in await TransferLine.filter(transfer=receipt).all():
            await line.update(done_qty=line.planned_qty)
        await receipt.action_validate()

    async def test_fifo_receipt_valued_at_po_price(self):
        Product = get_model("Product")
        CostLayer = get_model("CostLayer")
        product, variant = await self._product("FIFO PP", "FIFO")
        if not variant:
            self.skipTest("product variant fixture not found")

        await self._receive(variant, 10, 8.0)

        layer = await CostLayer.filter(
            product_variant=variant, move_type="Receipt", quantity__gt=0,
        ).first()
        self.assertIsNotNone(layer)
        self.assertAlmostEqual(float(layer.unit_cost), 8.0, places=2)
        self.assertAlmostEqual(float(layer.total_cost), 80.0, places=2)
        # FIFO read points at the (only) received layer's actual price.
        product = await Product.filter(id=product.id).first()
        self.assertAlmostEqual(float(await product.get_cost()), 8.0, places=2)

    async def test_fifo_two_receipts_keep_distinct_layer_prices(self):
        CostLayer = get_model("CostLayer")
        product, variant = await self._product("FIFO PP2", "FIFO")
        if not variant:
            self.skipTest("product variant fixture not found")

        await self._receive(variant, 10, 8.0)
        await self._receive(variant, 10, 12.0)

        layers = await CostLayer.filter(
            product_variant=variant, move_type="Receipt", quantity__gt=0,
        ).order_by("id ASC").all()
        self.assertEqual(len(layers), 2)
        self.assertAlmostEqual(float(layers[0].unit_cost), 8.0, places=2)
        self.assertAlmostEqual(float(layers[1].unit_cost), 12.0, places=2)

    async def test_average_receipts_move_toward_po_prices(self):
        Product = get_model("Product")
        product, variant = await self._product("AVCO PP", "Average")
        if not variant:
            self.skipTest("product variant fixture not found")

        await self._receive(variant, 10, 8.0)   # avg 8.00
        await self._receive(variant, 10, 12.0)  # avg (80 + 120) / 20 = 10.00

        variant = await get_model("ProductVariant").filter(id=variant.id).first()
        self.assertAlmostEqual(float(await variant.get_cost_price()), 10.0, places=2)
        self.assertAlmostEqual(float(await product.get_cost()), 10.0, places=2)


class TestKitReceiptCostAllocation(TestCase):
    """A kit is purchased at one price but received as its components. That price must
    be spread across the components (relative value) so FIFO/Average value each at its
    share of what was paid — not 0."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")

        self.company = await Company.create(name="Kit Cost Co")
        self.stock_location = await Location.create(name="KC Stock", location_type="Storage")
        self.vendor_location = await Location.create(name="KC Vendor", location_type="Supplier")
        self.warehouse = await Warehouse.create(name="KC WH", code="KCW", company=self.company)
        self.receipt_type = await TransferType.create(
            name="KC Receipts", code="KCT-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse, default_source_location=self.vendor_location,
            default_dest_location=self.stock_location,
        )
        self.vendor = await Contact.create(name="KC Vendor Co", is_vendor=True)

        # FIFO components so the allocated cost flows into valuation; cost_price gives
        # the relative-value basis (A:6, B:4 -> 60/40 split of the kit total).
        self.fifo_cat = await ProductCategory.create(name="KC FIFO Cat", costing_method="FIFO")
        self.comp_a = await Product.create(
            name="KC Component A", track_inventory=True, tracking="None",
            category=self.fifo_cat.id, cost_price=6.0,
        )
        self.comp_b = await Product.create(
            name="KC Component B", track_inventory=True, tracking="None",
            category=self.fifo_cat.id, cost_price=4.0,
        )
        self.var_a = await ProductVariant.filter(product=self.comp_a).first()
        self.var_b = await ProductVariant.filter(product=self.comp_b).first()

        # Kit product with a Kit BoM: 1 A + 1 B per kit.
        self.kit = await Product.create(name="KC Kit", is_kit=True)
        self.kit_variant = await ProductVariant.filter(product=self.kit).first()
        bom = await Bom.create(product=self.kit, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=self.var_a, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=self.var_b, quantity=1.0)

    async def test_kit_price_allocated_across_component_receipts(self):
        if not self.kit_variant or not self.var_a or not self.var_b:
            self.skipTest("product variant fixtures not found")
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        CostLayer = get_model("CostLayer")

        # Buy 5 kits @ $20 -> $100 total, split 60/40 by component value:
        # A = 100 * (6*5)/(6*5 + 4*5) = 60 over 5 units = $12/unit; B = $8/unit.
        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="KC Kit",
            product_variant=self.kit_variant.id, quantity=5, unit_price=20.0,
        )
        await po.action_confirm()
        receipt = await Transfer.filter(origin=po.name).first()
        self.assertIsNotNone(receipt)
        for line in await TransferLine.filter(transfer=receipt).all():
            await line.update(done_qty=line.planned_qty)
        await receipt.action_validate()

        layer_a = await CostLayer.filter(
            product_variant=self.var_a, move_type="Receipt", quantity__gt=0,
        ).first()
        layer_b = await CostLayer.filter(
            product_variant=self.var_b, move_type="Receipt", quantity__gt=0,
        ).first()
        self.assertIsNotNone(layer_a)
        self.assertIsNotNone(layer_b)
        self.assertAlmostEqual(float(layer_a.unit_cost), 12.0, places=2)
        self.assertAlmostEqual(float(layer_b.unit_cost), 8.0, places=2)
        # The whole kit price is capitalized, nothing lost: 5*12 + 5*8 = 100.
        self.assertAlmostEqual(
            float(layer_a.total_cost) + float(layer_b.total_cost), 100.0, places=2
        )


class TestOnOrderRouteSameWrite(TestCase):
    """A constraint reading an O2M/M2M sees the relation as the write will leave it.

    The 'On Demand' check reads `routes`, but relational commands are applied AFTER
    @Model.validate runs. Staging only the scalar meant the constraint resolved
    `routes` back to the pre-write rows: assigning the Supply route and switching
    Procurement to 'On Demand' in one save (exactly what the product form sends when
    a user ticks 'Buy' and 'On Demand' together) was rejected for having no route —
    the route it was being given in the very same write.
    """

    async def setUp(self):
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")

        self.buy_route = await Route.create(
            name="Same-Write Buy Route",
            code=f"SWB-{uuid.uuid4().hex[:6]}",
            route_type="Supply",
            applies_to_product=True,
        )
        await RouteStep.create(
            route=self.buy_route,
            sequence=10,
            name="Buy Step",
            action="Buy",
        )

    async def test_route_and_trigger_in_one_update(self):
        Product = get_model("Product")
        product = await Product.create(name="Same-Write Update Product", track_inventory=True)

        await product.update(
            routes=[["set", [self.buy_route.id]]],
            procurement_trigger="On Demand",
        )

        await product.fetch_related("routes")
        self.assertEqual(product.procurement_trigger, "On Demand")
        self.assertEqual([r.id for r in product.routes], [self.buy_route.id])

    async def test_route_and_trigger_in_one_create(self):
        Product = get_model("Product")
        product = await Product.create(
            name="Same-Write Create Product",
            track_inventory=True,
            routes=[["link", [self.buy_route.id]]],
            procurement_trigger="On Demand",
        )

        await product.fetch_related("routes")
        self.assertEqual(product.procurement_trigger, "On Demand")
        self.assertIn(self.buy_route.id, [r.id for r in product.routes])

    async def test_unlinking_the_only_route_still_rejected(self):
        """The staging must not make the constraint blind — dropping the route that
        made 'On Demand' legal, in the same write, is still refused."""
        Product = get_model("Product")
        product = await Product.create(name="Same-Write Unlink Product", track_inventory=True)
        await product.update(
            routes=[["set", [self.buy_route.id]]],
            procurement_trigger="On Demand",
        )

        with self.assertRaises(UserError):
            await product.update(routes=[["clear"]])


class TestReceiptBackorderKeepsPurchaseLink(TestCase):
    """A short receipt's backorder stays attached to the order that raised it.

    Same rule as a delivery backorder: the follow-up receipt is the same demand, so it
    carries the purchase-line FK. Without it the order's received quantity freezes at
    the partial figure and it can never reach Fully Received, even after the balance
    physically arrives.
    """

    async def test_partial_receipt_backorder_carries_purchase_line(self):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Product = get_model("Product")
        Contact = get_model("Contact")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        product = await Product.create(name="BO Receipt Widget", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        vendor = await Contact.create(name="BO Receipt Vendor", is_vendor=True)
        po = await PurchaseOrder.create(vendor=vendor.id)
        await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="BO Receipt Line",
            product_variant=variant.id, quantity=10, unit_price=8.0,
        )
        await po.action_confirm()

        receipt = await Transfer.filter(origin=po.name).first()
        self.assertIsNotNone(receipt)

        # Only 6 of the 10 turn up; the balance flows into a backorder.
        for line in await TransferLine.filter(transfer=receipt).all():
            await line.update(done_qty=6)
        await receipt.with_ctx(create_backorder=True).action_validate()

        backorder = await Transfer.filter(backorder_of=receipt.id).first()
        self.assertIsNotNone(backorder, "short receipt must raise a backorder")

        po_line = await PurchaseOrderLine.filter(order=po.id, display_type="Product").first()
        bo_plans = await TransferPlan.filter(transfer=backorder).all()
        self.assertTrue(bo_plans)
        for plan in bo_plans:
            self.assertEqual(plan.purchase_line_id, po_line.id)
        self.assertAlmostEqual(sum(p.quantity for p in bo_plans), 4.0, places=2)

        po = await PurchaseOrder.filter(id=po.id).first()
        await po.compute_receipts_count()
        self.assertEqual(po.receipts_count, 2)

        # Receiving the balance completes the order rather than stalling at 6.
        for line in await TransferLine.filter(transfer=backorder).all():
            await line.update(done_qty=line.planned_qty)
        await backorder.action_validate()

        po_line = await PurchaseOrderLine.filter(id=po_line.id).first()
        await po_line.compute_qty_received()
        self.assertAlmostEqual(float(po_line.qty_received or 0), 10.0, places=2)


class TestDedicatedDeliveryLifecycle(TestOnOrderBuyProcurement):
    """A "To Order" delivery has to survive Unreserve and be held when its supply lands.

    Its plan is deliberately never served from free stock, and that skip used to be the
    ONLY thing `reserve_available_stock` did for it — so it could neither be rebuilt after
    Unreserve deleted its lines, nor reserved when the goods it caused to be ordered
    arrived. The Reservations tab promised the second in words ("will be reserved
    automatically once the supply arrives — no action needed") while nothing implemented it.
    """

    async def setUp(self):
        await super().setUp()
        TransferType = get_model("TransferType")
        # The base fixture's delivery type reserves nothing by policy, which would reach the
        # same no-reservation branch for its own reason and prove nothing about dedication.
        self.reserving_tt = await TransferType.create(
            name="OOB Reserving Deliveries",
            code="OOB-OUT-R",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_loc,
            default_dest_location=self.customer_loc,
            reservation_policy="Partial",
        )
        await self.product.update(procurement_trigger="To Order")

    async def _dedicated_delivery(self, qty=10):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.reserving_tt,
            warehouse=self.warehouse,
            source_location=self.stock_loc,
            dest_location=self.customer_loc,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=qty)
        await transfer.action_confirm()
        return await Transfer.filter(id=transfer.id).first()

    async def _stock(self, qty):
        await get_model("StockLevel").update_quantity(
            product_variant=self.variant, location=self.stock_loc, quantity_change=qty
        )

    async def _lines(self, transfer):
        return await get_model("TransferLine").filter(transfer=transfer.id).all()

    async def test_confirm_creates_an_unreserved_line_and_stays_waiting(self):
        """The baseline, and the screen that started this: a To Order delivery gets its
        operation row, holds nothing, and must say so.

        It used to read READY over a row holding nothing, because coverage was counted from
        rows rather than from reservations."""
        await self._stock(50)
        transfer = await self._dedicated_delivery(10)

        lines = await self._lines(transfer)
        self.assertEqual(len(lines), 1)
        self.assertAlmostEqual(lines[0].planned_qty, 10, places=2)
        self.assertIsNone(lines[0].reservation_id, "free stock is not taken for a To Order plan")
        self.assertEqual(transfer.state, "Waiting", "nothing is held, so it is not ready to pick")
        self.assertFalse(transfer.is_fully_reserved)

    async def test_reserve_does_not_take_free_stock(self):
        """Reserve Stock must still decline to serve it speculatively."""
        await self._stock(50)
        transfer = await self._dedicated_delivery(10)

        await transfer.reserve_available_stock()

        lines = await self._lines(transfer)
        self.assertEqual(len(lines), 1)
        self.assertIsNone(lines[0].reservation_id)

    async def test_unreserve_keeps_the_row(self):
        """Unreserve releases the claim and leaves the work. On a dedicated plan there was
        never a claim to release, so the row simply stays as it was."""
        await self._stock(50)
        transfer = await self._dedicated_delivery(10)

        await transfer.action_unreserve_stock()

        lines = await self._lines(transfer)
        self.assertEqual(len(lines), 1, "the demand still has to move, so it still has a row")
        self.assertAlmostEqual(lines[0].planned_qty, 10, places=2)
        self.assertIsNone(lines[0].reservation_id)

    async def test_reserve_rebuilds_lines_that_went_missing(self):
        """The safety net. Unreserve no longer deletes rows, but transfers stranded by the
        version that did — plans, no lines, nothing able to make them again for a dedicated
        plan — must still be recoverable."""
        TransferLine = get_model("TransferLine")
        await self._stock(50)
        transfer = await self._dedicated_delivery(10)
        await TransferLine.delete(await self._lines(transfer))
        self.assertEqual(len(await self._lines(transfer)), 0)

        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        await transfer.reserve_available_stock()

        lines = await self._lines(transfer)
        self.assertEqual(len(lines), 1, "Reserve rebuilds the operation row")
        self.assertAlmostEqual(lines[0].planned_qty, 10, places=2)
        self.assertIsNone(lines[0].reservation_id, "rebuilt, still not served from free stock")

    async def test_arriving_supply_reserves_the_waiting_delivery(self):
        """What the tab has always promised. `supply_arrived` is set by the release paths
        that run when the demand's own supply is received or produced."""
        await self._stock(50)
        transfer = await self._dedicated_delivery(10)

        await transfer.reserve_available_stock(supply_arrived=True)

        lines = await self._lines(transfer)
        self.assertEqual(len(lines), 1)
        line = await get_model("TransferLine").filter(id=lines[0].id).prefetch_related("reservation").first()
        self.assertIsNotNone(line.reservation, "the units that landed are held for this order")
        self.assertAlmostEqual(line.reservation.quantity, 10, places=2)
        self.assertEqual(line.reservation.state, "Reserved")

        # The badge follows the stock, not the row: the same row that read Waiting a moment
        # ago now reads Ready, and nothing appeared or disappeared to say so.
        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        await transfer._check_availability()
        self.assertEqual(transfer.state, "Ready")

    async def test_arrival_holds_nothing_when_the_goods_are_not_there_yet(self):
        """A partial receipt, or a sweep that fires early: the line keeps its quantity and
        stays unreserved rather than shrinking to what happens to be on the shelf."""
        transfer = await self._dedicated_delivery(10)

        await transfer.reserve_available_stock(supply_arrived=True)

        lines = await self._lines(transfer)
        self.assertEqual(len(lines), 1)
        self.assertAlmostEqual(lines[0].planned_qty, 10, places=2)
        self.assertIsNone(lines[0].reservation_id)

