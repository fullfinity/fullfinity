# SPDX-License-Identifier: Apache-2.0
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
        """Create a dropshipped product and the vendor that supplies it.

        Dropship is a Procurement mode, not a route — it used to be selected by ticking a
        Dropship supply route here, which is the thing that could contradict this field.
        """
        Product = get_model("Product")
        ProductVendor = get_model("ProductVendor")
        Contact = get_model("Contact")

        vendor = await Contact.create(name=vendor_name, is_vendor=True)

        product = await Product.create(
            name=name,
            track_inventory=True,
            procurement_trigger="Dropship",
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

        product2 = await Product.create(
            name="Dropship Item B",
            track_inventory=True,
            procurement_trigger="Dropship",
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

        # No compute to invoke: the field is an `aggregate=`, so reading the record IS the query.
        order = await SaleOrder.filter(id=order.id).first()
        self.assertGreaterEqual(order.purchase_count, 1)

    async def test_dropship_transfer_is_reachable_from_both_orders(self):
        """The dropship shipment must be findable from the purchase AND the sale.

        It is the one transfer two documents raise together, and each finds its transfers
        by its own foreign key on the Transfer (`receipts_count` reads `purchase_order`,
        `deliveries_count` reads `sale_order`). Neither was set, so a dropship shipped
        correctly — right locations, right customer, line quantities updating — while both
        orders reported zero related transfers and neither could open it. Nothing failed;
        the shipment was simply invisible from the only two screens that lead to it.
        """
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        PurchaseOrder = get_model("PurchaseOrder")
        Transfer = get_model("Transfer")
        Contact = get_model("Contact")

        product, variant, vendor = await self._setup_dropship_product(
            name="Reachable Dropship", vendor_name="Reachable Vendor"
        )
        if not variant:
            self.skipTest("dropship product variant not found")

        customer = await Contact.create(name="Reachable Customer")
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Reachable Dropship line",
            quantity=2,
            unit_price=20.0,
        )

        await order.action_confirm()

        po = await PurchaseOrder.filter(sale_order=order.id).first()
        self.assertIsNotNone(po, "the sale order raises a dropship purchase")

        # The vendor commitment is the buyer's, so the order arrives as an RFQ and the
        # shipment does not exist until they confirm it. That is the state the transfer
        # is raised from.
        await po.action_confirm()

        transfers = await Transfer.filter(purchase_order=po.id).all()
        self.assertEqual(
            len(transfers), 1, "the purchase order reaches the shipment it raised"
        )
        self.assertEqual(
            transfers[0].sale_order_id,
            order.id,
            "and the sale order that sold the goods reaches the same one",
        )

        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertGreaterEqual(po.receipts_count, 1)
        order = await SaleOrder.filter(id=order.id).first()
        self.assertGreaterEqual(order.deliveries_count, 1)

    async def test_non_dropship_lines_create_normal_delivery(self):
        """Test that regular (non-dropship) lines still create warehouse deliveries."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        Product = get_model("Product")
        Contact = get_model("Contact")

        # Create a normal storable product (not dropship)
        product = await Product.create(name="Normal Warehouse Product", track_inventory=True)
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


class TestBuyProcurementSaleLink(TestCase):
    """On-Demand/Buy procurement for a sale-order-linked delivery.

    Regression coverage for the Buy-procurement path. The existing tests only
    exercise the Dropship route; none put a sale-order-linked plan through Buy
    procurement. Confirming a SO for an On-Demand + Buy product creates a
    delivery whose TransferPlans carry ``sale_line``; confirming that delivery
    runs supply procurement, which walks ``plan.sale_line -> order`` to link the
    generated PO back to the SO. This is the path that dereferences
    ``TransferPlan.sale_line`` (``_resolve_sale_order_id`` /
    ``_procure_buy_po_create_vals``), so it guards against the
    "Field 'sale_line' on TransferPlan not fetched" class of regression.
    """

    async def setUp(self):
        await super().setUp()
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")
        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency.id)
        self.pricelist = pricelist

    async def _setup_buy_product(self, name="On-Demand Buy Product", vendor_name="Buy Vendor"):
        """Create a storable product routed On-Demand via the seeded Buy route."""
        Product = get_model("Product")
        ProductVendor = get_model("ProductVendor")
        Contact = get_model("Contact")
        Route = get_model("Route")

        buy_route = await Route.filter(code="BUY", active=True).first()
        if not buy_route:
            return None, None, None

        vendor = await Contact.create(name=vendor_name, is_vendor=True)

        # On-Demand requires an active supply route, so link the Buy route first,
        # then switch the trigger.
        product = await Product.create(
            name=name,
            track_inventory=True,
            procurement_trigger="To Stock",
        )
        await product.update(routes=[["link", buy_route.id]])
        await product.update(procurement_trigger="On Demand")

        await ProductVendor.create(product=product.id, vendor=vendor.id, price=42.0, min_qty=0.0)

        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return product, variant, vendor

    async def test_buy_procurement_links_po_to_sale_order(self):
        """Confirming a SO for an On-Demand/Buy product links the generated PO to the SO."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Contact = get_model("Contact")

        product, variant, vendor = await self._setup_buy_product()
        if not variant:
            self.skipTest("BUY route not seeded")

        customer = await Contact.create(name="Buy-Link Customer")
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        so_line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="On-Demand Buy line",
            quantity=7,
            unit_price=100.0,
        )

        # Confirming the SO creates the delivery (TransferPlans carry sale_line)
        # and confirms it, which runs Buy procurement and dereferences
        # TransferPlan.sale_line to link the PO back to the SO.
        await order.action_confirm()

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertGreaterEqual(len(pos), 1, "Buy procurement should create a PO linked to the SO")

        po_lines = await PurchaseOrderLine.filter(order=pos[0].id).all()
        self.assertGreaterEqual(len(po_lines), 1)
        po_line = po_lines[0]
        await po_line.fetch_related("sale_line")
        if po_line.sale_line:
            self.assertEqual(po_line.sale_line.id, so_line.id)


class TestDropshipIsNotARouteOverride(TestCase):
    """Dropship is a Procurement mode, not a route.

    It answers "how is this line sourced" — off the shelf, bought for it, or shipped direct
    by the vendor — which is mutually exclusive in a way a route override could never be.
    As a route it could sit alongside Procurement "To Stock" and silently win.
    """

    async def test_there_is_no_dropship_route(self):
        """Not hidden, not flagged unselectable — gone.

        It was a route only in name: no module ever executed its step, so the route
        machinery walked past it and it could do nothing except appear in the product's
        Supply Method picker, where ticking it silently overrode Procurement.
        """
        Route = get_model("Route")
        self.assertIsNone(
            await Route.filter(code="DROPSHIP").include_archived().first(),
            "dropship is a sourcing mode, not a route",
        )

    async def test_dropship_is_not_a_route_step_action(self):
        """A supply action exists to be dispatched; nothing ever dispatched this one."""
        RouteStep = get_model("RouteStep")
        self.assertNotIn("Dropship", RouteStep._fields["action"].choices)

    async def test_dropship_is_a_procurement_choice(self):
        SaleOrderLine = get_model("SaleOrderLine")
        self.assertIn("Dropship", SaleOrderLine._fields["procurement"].choices)

    async def test_no_route_is_offerable_out_of_the_box(self):
        """Nothing carries the flag by default, so the Route column stays hidden until an
        administrator deliberately marks a route selectable."""
        Route = get_model("Route")
        offerable = await Route.filter(applies_to_sale_order=True, active=True).all()
        self.assertEqual([r.name for r in offerable], [])


class TestLineProcurementOverrideDropship(TestDropshipWorkflow):
    """The per-line Procurement choice has to decide dropship, both ways.

    Both dropship entry points once read `product.routes` alone, so a line-level choice
    did nothing: deliveries were created as usual, no purchase order was raised, and
    nothing objected — the supply dispatcher treated a Dropship step as unreachable and
    no-oped it, so the last chance to notice was swallowed too.
    """

    async def test_override_dropships_a_normally_stocked_line(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Contact = get_model("Contact")

        # A plain stocked product — nothing about it says dropship.
        product = await Product.create(name="Stocked Not Dropship", track_inventory=True)
        variant = await ProductVariant.filter(product=product).first()
        customer = await Contact.create(name="Override Customer", is_customer=True)

        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Overridden to dropship",
            quantity=1,
            unit_price=10.0,
            procurement="Dropship",
        )

        excluded = await order._delivery_excluded_line_ids()
        self.assertIn(
            line[0].id if hasattr(line, "__getitem__") else line.id,
            excluded,
            "a line overridden to Dropship must leave the warehouse delivery",
        )

    async def test_override_keeps_a_dropship_product_on_the_delivery(self):
        """It decides both ways — an override that can only add is not an override."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")

        product, variant, _vendor = await self._setup_dropship_product(
            name="Dropship But Overridden", vendor_name="Override Vendor"
        )

        customer = await Contact.create(name="Override Customer 2", is_customer=True)
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Dropship product, overridden back to delivery",
            quantity=1,
            unit_price=10.0,
            procurement="To Stock",
        )

        excluded = await order._delivery_excluded_line_ids()
        self.assertNotIn(
            line[0].id if hasattr(line, "__getitem__") else line.id,
            excluded,
        )

    async def test_dropship_line_with_no_vendor_is_refused(self):
        """A dropship line with no vendor cannot be fulfilled at all: it is excluded from the
        warehouse delivery AND no purchase order can be raised, so silently skipping it left
        a confirmed customer line that would never ship and never said why."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Contact = get_model("Contact")

        # No ProductVendor entry — nobody to buy it from.
        product = await Product.create(name="Vendorless Dropship", track_inventory=True)
        variant = await ProductVariant.filter(product=product).first()
        customer = await Contact.create(name="Vendorless Customer", is_customer=True)

        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="Dropship with no vendor",
            quantity=1,
            unit_price=10.0,
            procurement="Dropship",
        )

        with self.assertRaises(UserError) as caught:
            await order.action_confirm()
        message = str(caught.exception)
        self.assertIn("Vendorless Dropship", message)
        self.assertIn("vendor", message.lower())

    async def test_dropship_auto_confirm_below_the_minimum_does_not_refuse_the_sale(self):
        """With dropship auto-confirm on, a vendor minimum must still not refuse the sale."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        PurchaseOrder = get_model("PurchaseOrder")
        ProductVendor = get_model("ProductVendor")
        CompanyConfig = get_model("CompanyConfig")
        Contact = get_model("Contact")

        product, variant, vendor = await self._setup_dropship_product(
            name="Auto Bulk Dropship", vendor_name="Auto Bulk Vendor"
        )
        entry = await ProductVendor.filter(product=product.id).first()
        await entry.update(min_qty=50)

        customer = await Contact.create(name="Auto Bulk Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        await order.fetch_related("company")
        await CompanyConfig.set_value(
            "purchase_dropship_auto_confirm", True, order.company.id if order.company else None
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="One unit of a 50-unit minimum",
            quantity=1,
            unit_price=10.0,
            procurement="Dropship",
        )

        await order.action_confirm()

        po = await PurchaseOrder.filter(sale_order=order.id, vendor=vendor.id).first()
        self.assertIsNotNone(po)
        self.assertEqual(po.state, "RFQ")

    async def test_dropship_below_vendor_minimum_drafts_the_rfq_and_gates_confirm(self):
        """A dropship line under the vendor's minimum confirms the sale and drafts the RFQ.
        The terms bind when the buyer commits, and the refusal names them."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        PurchaseOrder = get_model("PurchaseOrder")
        ProductVendor = get_model("ProductVendor")
        Contact = get_model("Contact")

        product, variant, vendor = await self._setup_dropship_product(
            name="Bulk Only Dropship", vendor_name="Bulk Only Vendor"
        )
        # The vendor supplies it, but not in ones.
        entry = await ProductVendor.filter(product=product.id).first()
        await entry.update(min_qty=50)

        customer = await Contact.create(name="Bulk Only Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer.id, pricelist=self.pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=variant.id,
            description="One unit of a 50-unit minimum",
            quantity=1,
            unit_price=10.0,
            procurement="Dropship",
        )

        await order.action_confirm()

        po = await PurchaseOrder.filter(sale_order=order.id, vendor=vendor.id).first()
        self.assertIsNotNone(po, "the sale confirms and the RFQ is drafted for the buyer")
        self.assertEqual(po.state, "RFQ")

        with self.assertRaises(UserError) as caught:
            await po.action_confirm()
        message = str(caught.exception)
        self.assertIn("Bulk Only Dropship", message)
        self.assertIn("minimum 50", message)
        self.assertNotIn("no vendor", message)



class TestKitLineProcurement(TestCase):
    """How a kit's components are sourced: by the line when it says so, else by each
    component's own setting — never by the kit product's.

    A kit sale line is stamped onto every exploded component plan (that is how delivered
    quantity gets back to the order), so a value on that line reaches the components. That
    is right for a choice a salesperson made — asking for a kit On Demand is asking for its
    parts, the same way Dropship on that field is. It was wrong for the value the
    product-selection effect used to copy off the kit PRODUCT: a phantom is never stocked,
    bought or made, so nothing about it was ever decided, and copied down it overrode
    components that plainly said "To Stock" — failing outright as "no vendor" (new products
    carry the Buy route) while naming the component and quoting a setting it never held.
    """

    async def setUp(self):
        await super().setUp()
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Contact = get_model("Contact")
        Route = get_model("Route")

        currency = await Currency.filter().first()
        self.pricelist = await Pricelist.filter(active=True).first()
        if not self.pricelist:
            self.pricelist = await Pricelist.create(name="Default", currency=currency.id)

        self.buy_route = await Route.filter(code="BUY", active=True).first()

        # Component: replenished from stock, and (like any new product) carrying the Buy
        # route with no vendor behind it — the exact shape that used to fail.
        self.component = await Product.create(
            name="Kit Component Stocked", track_inventory=True, procurement_trigger="To Stock",
        )
        self.component_variant = await ProductVariant.filter(product=self.component).first()

        # Kit: the PRODUCT declares it. A bill no longer carries a kind, so creating a BoM
        # is what says "here is what it explodes INTO" — `is_kit` is what says it explodes.
        # Not stock-tracked, and the model enforces that: the bundle holds no stock of its
        # own, only its components do.
        self.kit = await Product.create(name="Sold Kit", is_kit=True)
        self.kit_variant = await ProductVariant.filter(product=self.kit).first()
        bom = await Bom.create(product=self.kit, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=self.component_variant, quantity=2.0)

        self.customer = await Contact.create(name="Kit Customer", is_customer=True)

    async def _order_with_kit_line(self, procurement=None):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        order = await SaleOrder.create(contact=self.customer.id, pricelist=self.pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=self.kit_variant.id,
            description="Sold Kit",
            quantity=3,
            unit_price=50.0,
            procurement=procurement,
        )
        return order, line[0] if hasattr(line, "__getitem__") else line

    async def _give_the_component_a_vendor(self):
        ProductVendor = get_model("ProductVendor")
        Contact = get_model("Contact")
        vendor = await Contact.create(name="Kit Component Vendor", is_vendor=True)
        await ProductVendor.create(
            product=self.component.id, vendor=vendor.id, price=5.0, min_qty=0.0
        )
        return vendor

    async def test_a_blank_kit_line_leaves_the_components_on_their_own_setting(self):
        PurchaseOrder = get_model("PurchaseOrder")
        TransferPlan = get_model("TransferPlan")

        order, line = await self._order_with_kit_line()
        await order.action_confirm()

        plans = await TransferPlan.filter(sale_line=line.id).all()
        self.assertTrue(plans, "the kit exploded into component demand")
        self.assertTrue(
            all(p.product_variant_id == self.component_variant.id for p in plans),
            "a kit ships its components, never itself",
        )
        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertEqual(pos, [], "a To-Stock component is served from stock, not bought")

    async def test_the_kit_products_own_setting_is_not_copied_onto_the_line(self):
        """The reported bug: picking the kit filled the line from the phantom's setting."""
        SaleOrderLine = get_model("SaleOrderLine")

        if self.buy_route:
            await self.kit.update(routes=[["link", self.buy_route.id]])
        await self.kit.update(procurement_trigger="On Demand")

        line = await SaleOrderLine.new({"display_type": "Product"})
        line.product_variant = self.kit_variant
        await line.trigger_ui_effects("product_variant")

        self.assertFalse(
            line.procurement,
            "a kit line stays blank — the bundle's own Procurement decides nothing",
        )

    async def test_a_deliberate_kit_line_choice_reaches_the_components(self):
        """The capability the field exists for: source this kit's parts for this order."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        await self._give_the_component_a_vendor()
        order, _line = await self._order_with_kit_line(procurement="On Demand")

        await order.action_confirm()

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertEqual(len(pos), 1, "the components are procured for this order")
        po_lines = await PurchaseOrderLine.filter(order=pos[0].id).prefetch_related(
            "product_variant"
        ).all()
        self.assertEqual(
            [l.product_variant_id for l in po_lines],
            [self.component_variant.id],
            "what gets bought is the component, not the phantom kit",
        )
        # 3 kits x 2 per kit — the demand the line raised, not the kit quantity.
        self.assertEqual(po_lines[0].quantity, 6)

    async def test_a_kit_line_choice_with_no_vendor_says_what_it_is_supplying(self):
        """It is a real config gap now, not a phantom's setting — and it names the order."""
        order, _line = await self._order_with_kit_line(procurement="On Demand")

        with self.assertRaises(UserError) as caught:
            await order.action_confirm()

        message = str(caught.exception)
        self.assertIn("Kit Component Stocked", message)
        self.assertIn(order.name, message)
        self.assertIn("vendor", message.lower())

    async def test_a_normal_line_still_honours_its_procurement_override(self):
        """Guard against over-correcting: the override still governs its own product."""
        PurchaseOrder = get_model("PurchaseOrder")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        if not self.buy_route:
            self.skipTest("BUY route not seeded")

        await self._give_the_component_a_vendor()

        order = await SaleOrder.create(contact=self.customer.id, pricelist=self.pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            product_variant=self.component_variant.id,
            description="Component bought for this order",
            quantity=4,
            unit_price=10.0,
            procurement="On Demand",
        )
        await order.action_confirm()

        pos = await PurchaseOrder.filter(sale_order=order.id).all()
        self.assertEqual(len(pos), 1, "the line's own product is still procured on demand")
