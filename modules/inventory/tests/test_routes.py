# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestRoute(TestCase):
    """Test Route model."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")

        self.company = await Company.create(name="Test Company Routes")

        # Create locations
        self.supplier_loc = await Location.create(
            name="Suppliers",
            location_type="Supplier",
        )
        self.customer_loc = await Location.create(
            name="Customers",
            location_type="Customer",
        )
        self.stock_loc = await Location.create(
            name="Stock",
            location_type="Storage",
        )
        self.input_loc = await Location.create(
            name="Input",
            location_type="Storage",
        )
        self.output_loc = await Location.create(
            name="Output",
            location_type="Storage",
        )

    async def test_create_route(self):
        """Test creating a basic route."""
        Route = get_model("Route")

        route = await Route.create(
            name="Test Route",
            code="TEST-RT",
            route_type="Reception",
        )

        self.assertIsNotNone(route.id)
        self.assertEqual(route.name, "Test Route")
        self.assertEqual(route.route_type, "Reception")
        self.assertTrue(route.active)
        self.assertFalse(route.is_system)

    async def test_create_route_with_steps(self):
        """Test creating a route with steps."""
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")
        TransferType = get_model("TransferType")

        # Create a transfer type
        transfer_type = await TransferType.create(
            name="Test Receipt",
            code="TST-IN",
            direction="Inbound",
            move_type="Receipt",
        )

        # Create route
        route = await Route.create(
            name="Two-Step Reception",
            code="2STEP-RECV",
            route_type="Reception",
        )

        # Create steps
        step1 = await RouteStep.create(
            route=route,
            sequence=10,
            name="Receive to Input",
            action="Pull",
            source_location=self.supplier_loc,
            dest_location=self.input_loc,
            transfer_type=transfer_type,
        )

        step2 = await RouteStep.create(
            route=route,
            sequence=20,
            name="Input to Stock",
            action="Pull",
            source_location=self.input_loc,
            dest_location=self.stock_loc,
        )

        # Verify steps
        await route.fetch_related("steps")
        self.assertEqual(len(route.steps), 2)

        # Check ordering
        steps = sorted(route.steps, key=lambda s: s.sequence)
        self.assertEqual(steps[0].name, "Receive to Input")
        self.assertEqual(steps[1].name, "Input to Stock")

    async def test_route_chain_creates_downstream_transfer(self):
        """Confirming a transfer should create downstream transfers from route steps."""
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        warehouse = await Warehouse.create(
            name="Route Chain WH",
            code="RC-WH",
            company=self.company,
            reception_steps="Two-Step",
            delivery_steps="Direct",
        )

        receipt_type = await TransferType.filter(
            code="RC-WH-IN",
            warehouse=warehouse,
        ).first()

        product = await Product.create(
            name="Route Chain Product",
            track_inventory=True,
        )
        variant = await ProductVariant.filter(product=product).first()

        await warehouse.fetch_related("location_input")

        # Use the same supplier location the route uses (first one in DB by type)
        Location = get_model("Location")
        supplier_loc = await Location.filter(location_type="Supplier").order_by("id ASC").first()

        transfer = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=warehouse,
            source_location=supplier_loc,
            dest_location=warehouse.location_input,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=variant,
            quantity=5,
        )

        await transfer.action_confirm()

        downstream = await Transfer.filter(origin_transfer=transfer).first()
        self.assertIsNotNone(downstream)
        self.assertEqual(downstream.source_location.id, warehouse.location_input.id)
        await warehouse.fetch_related("location_stock")
        self.assertEqual(downstream.dest_location.id, warehouse.location_stock.id)

    async def test_route_is_pull_route(self):
        """Test is_pull_route method."""
        Route = get_model("Route")

        reception_route = await Route.create(
            name="Reception Route",
            code="RECV-TEST",
            route_type="Reception",
        )
        self.assertTrue(reception_route.is_pull_route())

        delivery_route = await Route.create(
            name="Delivery Route",
            code="DELV-TEST",
            route_type="Delivery",
        )
        self.assertTrue(delivery_route.is_pull_route())

        internal_route = await Route.create(
            name="Internal Route",
            code="INT-TEST",
            route_type="Internal",
        )
        self.assertFalse(internal_route.is_pull_route())
        self.assertTrue(internal_route.is_push_route())

    async def test_variant_qty_incoming_outgoing(self):
        """Pending receipt/delivery transfers surface as variant qty_incoming/qty_outgoing,
        and an empty variant reports a real 0 (not undefined) for the stat buttons."""
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        warehouse = await Warehouse.create(
            name="Qty WH",
            code="QTY-WH",
            company=self.company,
            reception_steps="Direct",
            delivery_steps="Direct",
        )

        product = await Product.create(name="Qty Product", track_inventory=True)
        variant = await ProductVariant.filter(product=product).first()

        # Baseline: nothing pending → a real 0, so the button renders "0" rather than blank.
        await variant.compute_stock_quantities()
        self.assertEqual(variant.qty_incoming, 0)
        self.assertEqual(variant.qty_outgoing, 0)

        await warehouse.fetch_related("location_stock")

        # A confirmed receipt of 5 units → qty_incoming = 5.
        receipt_type = await TransferType.filter(warehouse=warehouse, move_type="Receipt").first()
        receipt = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=warehouse,
            source_location=self.supplier_loc,
            dest_location=warehouse.location_stock,
        )
        await TransferPlan.create(transfer=receipt, product_variant=variant, quantity=5)
        await receipt.action_confirm()

        await variant.compute_stock_quantities()
        self.assertEqual(variant.qty_incoming, 5)
        self.assertEqual(variant.qty_outgoing, 0)

        # A confirmed delivery of 2 units → qty_outgoing = 2 (incoming unchanged).
        delivery_type = await TransferType.filter(warehouse=warehouse, move_type="Delivery").first()
        delivery = await Transfer.create(
            transfer_type=delivery_type,
            warehouse=warehouse,
            source_location=warehouse.location_stock,
            dest_location=self.customer_loc,
        )
        await TransferPlan.create(transfer=delivery, product_variant=variant, quantity=2)
        await delivery.action_confirm()

        await variant.compute_stock_quantities()
        self.assertEqual(variant.qty_incoming, 5)
        self.assertEqual(variant.qty_outgoing, 2)


class TestRouteStep(TestCase):
    """Test RouteStep model."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Route = get_model("Route")
        Product = get_model("Product")
        ProductCategory = get_model("ProductCategory")

        self.source_loc = await Location.create(
            name="Source",
            location_type="Storage",
        )
        self.dest_loc = await Location.create(
            name="Destination",
            location_type="Storage",
        )

        self.route = await Route.create(
            name="Test Route",
            code="STEP-TEST",
            route_type="Internal",
        )

        self.category = await ProductCategory.create(name="Test Category")
        self.product = await Product.create(
            name="Test Product",
            track_inventory=True,
            category=self.category,
        )

    async def test_create_step(self):
        """Test creating a route step."""
        RouteStep = get_model("RouteStep")

        step = await RouteStep.create(
            route=self.route,
            sequence=10,
            name="Move to Dest",
            action="Pull",
            source_location=self.source_loc,
            dest_location=self.dest_loc,
        )

        self.assertIsNotNone(step.id)
        self.assertEqual(step.action, "Pull")
        self.assertEqual(step.delay_days, 0)
        self.assertFalse(step.auto_confirm)
        self.assertTrue(step.propagate_cancel)

    async def test_step_matches_no_conditions(self):
        """Test step matches when no conditions set."""
        RouteStep = get_model("RouteStep")

        step = await RouteStep.create(
            route=self.route,
            sequence=10,
            name="No Conditions",
            action="Pull",
        )

        matches = await step.matches_conditions(
            product=self.product,
            quantity=100,
        )
        self.assertTrue(matches)

    async def test_step_matches_quantity_conditions(self):
        """Test step matches quantity conditions."""
        RouteStep = get_model("RouteStep")

        step = await RouteStep.create(
            route=self.route,
            sequence=10,
            name="Qty Conditions",
            action="Pull",
            min_qty=50,
            max_qty=200,
        )

        # Within range
        self.assertTrue(await step.matches_conditions(quantity=100))

        # Below min
        self.assertFalse(await step.matches_conditions(quantity=25))

        # Above max
        self.assertFalse(await step.matches_conditions(quantity=300))

    async def test_step_matches_category_conditions(self):
        """Test step matches product category conditions."""
        RouteStep = get_model("RouteStep")

        step = await RouteStep.create(
            route=self.route,
            sequence=10,
            name="Category Conditions",
            action="Pull",
            cond_product_categories=[["link", self.category.id]],
        )

        # Matching category
        self.assertTrue(await step.matches_conditions(product=self.product))

        # Create product in different category
        other_category = await get_model("ProductCategory").create(name="Other")
        other_product = await get_model("Product").create(
            name="Other Product",
            track_inventory=True,
            category=other_category,
        )

        # Non-matching category
        self.assertFalse(await step.matches_conditions(product=other_product))


class TestWarehouseRouteCreation(TestCase):
    """Test automatic route creation from warehouse presets."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Company = get_model("Company")

        self.company = await Company.create(name="Route Creation Test Co")

        # Create required external locations
        self.supplier_loc = await Location.create(
            name="Suppliers",
            location_type="Supplier",
        )
        self.customer_loc = await Location.create(
            name="Customers",
            location_type="Customer",
        )

    async def test_warehouse_creates_direct_routes(self):
        """Test that warehouse with Direct steps creates single-step routes."""
        Warehouse = get_model("Warehouse")
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")

        warehouse = await Warehouse.create(
            name="Direct WH",
            code="DIR-WH",
            company=self.company,
            reception_steps="Direct",
            delivery_steps="Direct",
        )

        # Check reception route was created
        reception_route = await Route.filter(code="DIR-WH-RECV").first()
        self.assertIsNotNone(reception_route)
        self.assertEqual(reception_route.route_type, "Reception")
        self.assertTrue(reception_route.is_system)

        # Check reception route has 1 step
        reception_steps = await RouteStep.filter(route=reception_route).all()
        self.assertEqual(len(reception_steps), 1)

        # Check delivery route was created
        delivery_route = await Route.filter(code="DIR-WH-DELV").first()
        self.assertIsNotNone(delivery_route)
        self.assertEqual(delivery_route.route_type, "Delivery")

        # Check delivery route has 1 step
        delivery_steps = await RouteStep.filter(route=delivery_route).all()
        self.assertEqual(len(delivery_steps), 1)

    async def test_warehouse_creates_two_step_routes(self):
        """Test that warehouse with Two-Step creates 2-step routes."""
        Warehouse = get_model("Warehouse")
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")

        warehouse = await Warehouse.create(
            name="Two-Step WH",
            code="2S-WH",
            company=self.company,
            reception_steps="Two-Step",
            delivery_steps="Two-Step",
        )

        # Check reception route has 2 steps
        reception_route = await Route.filter(code="2S-WH-RECV").first()
        reception_steps = await RouteStep.filter(route=reception_route).all()
        self.assertEqual(len(reception_steps), 2)

        # Check delivery route has 2 steps
        delivery_route = await Route.filter(code="2S-WH-DELV").first()
        delivery_steps = await RouteStep.filter(route=delivery_route).all()
        self.assertEqual(len(delivery_steps), 2)

    async def test_warehouse_creates_three_step_routes(self):
        """Test that warehouse with Three-Step creates 3-step routes."""
        Warehouse = get_model("Warehouse")
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")

        warehouse = await Warehouse.create(
            name="Three-Step WH",
            code="3S-WH",
            company=self.company,
            reception_steps="Three-Step",
            delivery_steps="Three-Step",
        )

        # Check reception route has 3 steps
        reception_route = await Route.filter(code="3S-WH-RECV").first()
        reception_steps = await RouteStep.filter(route=reception_route).all()
        self.assertEqual(len(reception_steps), 3)

        # Verify step sequence
        steps_sorted = sorted(reception_steps, key=lambda s: s.sequence)
        self.assertEqual(steps_sorted[0].name, "Receive to Input")
        self.assertEqual(steps_sorted[1].name, "Input to Quality Control")
        self.assertEqual(steps_sorted[2].name, "Quality Control to Stock")

        # Check delivery route has 3 steps
        delivery_route = await Route.filter(code="3S-WH-DELV").first()
        delivery_steps = await RouteStep.filter(route=delivery_route).all()
        self.assertEqual(len(delivery_steps), 3)


class TestPushTriggerRouteStep(TestCase):
    """Test reactive Push triggers, now modelled as RouteStep rows with
    trigger='Push' (replacing the former standalone PushTrigger model)."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Product = get_model("Product")
        ProductCategory = get_model("ProductCategory")
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")
        FkRouteStepProduct = get_model("FkRouteStepProduct")
        FkRouteStepProductCategory = get_model("FkRouteStepProductCategory")

        self.input_loc = await Location.create(
            name="Input Zone",
            location_type="Storage",
        )
        self.output_loc = await Location.create(
            name="Output Zone",
            location_type="Storage",
        )

        self.category = await ProductCategory.create(name="Push Category")
        self.product = await Product.create(
            name="Push Product",
            track_inventory=True,
            category=self.category,
        )
        ProductVariant = get_model("ProductVariant")
        self.product_variant = await ProductVariant.filter(product=self.product).first()

        self.route = await Route.create(
            name="Push Test Route",
            code="PUSH-TEST",
            route_type="Internal",
        )

        self.step = await RouteStep.create(
            route=self.route,
            sequence=10,
            name="Push Step",
            action="Push",
            trigger="Push",
            source_location=self.input_loc,
            dest_location=self.output_loc,
        )
        self.FkRouteStepProduct = FkRouteStepProduct
        self.FkRouteStepProductCategory = FkRouteStepProductCategory

    async def test_create_push_trigger_step(self):
        """A route step with trigger='Push' is just a RouteStep row."""
        self.assertIsNotNone(self.step.id)
        self.assertEqual(self.step.trigger, "Push")
        self.assertEqual(self.step.action, "Push")

    async def test_step_matches_all_when_unfiltered(self):
        """No product/category conditions = matches any variant."""
        self.assertTrue(await self.step._matches_product_variant(self.product_variant))

    async def test_step_matches_specific_product(self):
        """cond_products restricts the step to listed products."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        await self.FkRouteStepProduct.create(route_step=self.step, product=self.product)

        self.assertTrue(await self.step._matches_product_variant(self.product_variant))

        other_product = await Product.create(
            name="Other Product",
            track_inventory=True,
        )
        other_variant = await ProductVariant.filter(product=other_product).first()
        self.assertFalse(await self.step._matches_product_variant(other_variant))

    async def test_step_matches_category(self):
        """cond_product_categories restricts by category (with descendants)."""
        Product = get_model("Product")
        ProductCategory = get_model("ProductCategory")
        ProductVariant = get_model("ProductVariant")

        await self.FkRouteStepProductCategory.create(
            route_step=self.step,
            product_category=self.category,
        )

        self.assertTrue(await self.step._matches_product_variant(self.product_variant))

        other_category = await ProductCategory.create(name="Other Category")
        other_product = await Product.create(
            name="Other Cat Product",
            track_inventory=True,
            category=other_category,
        )
        other_variant = await ProductVariant.filter(product=other_product).first()
        self.assertFalse(await self.step._matches_product_variant(other_variant))


class TestTransferGroup(TestCase):
    """Test TransferGroup model."""

    async def test_get_or_create_group(self):
        """Ensure transfer group merges by key."""
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")
        Location = get_model("Location")
        TransferGroup = get_model("TransferGroup")

        company = await Company.create(name="Transfer Group Co")

        source = await Location.create(name="TG Source", location_type="Storage")
        dest = await Location.create(name="TG Dest", location_type="Storage")

        warehouse = await Warehouse.create(
            name="TG WH",
            code="TG-WH",
            company=company,
        )

        route = await Route.create(
            name="TG Route",
            code="TG-ROUTE",
            route_type="Internal",
            warehouse=warehouse,
        )

        step = await RouteStep.create(
            route=route,
            sequence=10,
            name="TG Step",
            action="Pull",
            source_location=source,
            dest_location=dest,
        )

        group_a = await TransferGroup.get_or_create_group(
            route=route,
            route_step=step,
            warehouse=warehouse,
            source_location=source,
            dest_location=dest,
        )
        group_b = await TransferGroup.get_or_create_group(
            route=route,
            route_step=step,
            warehouse=warehouse,
            source_location=source,
            dest_location=dest,
        )

        self.assertEqual(group_a.id, group_b.id)


class TestProcurementTrigger(TestCase):
    """Test On Demand procurement trigger during transfer confirmation."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.company = await Company.create(name="Procurement Trigger Co")

        self.stock_loc = await Location.create(name="PT Stock", location_type="Storage")
        self.customer_loc = await Location.create(name="PT Customer", location_type="Customer")
        self.supplier_loc = await Location.create(name="PT Supplier", location_type="Supplier")

        self.warehouse = await Warehouse.create(
            name="PT Warehouse",
            code="PT-WH",
            company=self.company,
        )

        self.outbound_tt = await TransferType.create(
            name="PT Deliveries",
            code="PT-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_loc,
            default_dest_location=self.customer_loc,
            reservation_policy="None",
        )

        self.inbound_tt = await TransferType.create(
            name="PT Receipts",
            code="PT-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_loc,
            default_dest_location=self.stock_loc,
        )

        # "On Demand" is contributed by the supply modules (purchase_inventory / mrp)
        # via `_selection_add`; with only `inventory` installed it is not an available
        # procurement mode, so these tests cover the To-Stock path and the gating.
        self.product = await Product.create(
            name="PT Product",
            track_inventory=True,
            procurement_trigger="To Stock",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

    async def test_on_order_unavailable_without_supply_module(self):
        """'On Demand' is a supply-module capability, not a base-inventory one.

        With only `inventory` installed, procure-on-demand cannot be fulfilled
        (no Buy/Manufacture action exists), so "On Demand" is not a valid
        `procurement_trigger` choice — setting it is rejected at write time. It
        becomes available only once purchase_inventory or mrp is installed.

        This is a base-only assertion, so it is meaningless once a supply module
        is present: mrp/purchase_inventory contribute "On Demand" as a valid choice
        (via `_selection_add`) AND a Manufacture/Buy Supply route, so the create
        succeeds. Detect that from the field's own choices — the exact signal the
        docstring describes — and skip rather than assert the opposite.
        """
        from fullfinity.engine.base import FullfinityError

        Product = get_model("Product")
        if "On Demand" in Product._fields["procurement_trigger"].choices:
            self.skipTest("a supply module (mrp/purchase_inventory) contributes 'On Demand'")

        with self.assertRaises(FullfinityError) as ctx:
            await Product.create(
                name="PT On Demand",
                track_inventory=True,
                procurement_trigger="On Demand",
            )
        self.assertIn("On Demand", str(ctx.exception))

    async def test_variant_procurement_accepts_every_offered_choice(self):
        """Every mode the variant's Procurement picker offers must be writable on it.

        The variant field mirrors the template's and writes through to it, so a mode a
        supply module contributes via `_selection_add` ("On Demand", 9 chars) has to fit
        the variant field's width too. Derived from base's own "To Stock" that width was
        8, and the write died at validation — after the picker had already offered it.
        """
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        # A demand-driven mode is refused on a product no Supply route can procure — the
        # validator's job, not this test's. So give it one the installed supply module
        # ships (Buy, Manufacture, …), or the loop dies on the rule instead of the width.
        procuring = None
        for route in await get_model("Route").filter(route_type="Supply", active=True).prefetch_related("steps").all():
            if any(step.action not in ("Pull", "Push") for step in route.steps or []):
                procuring = route
                break
        if procuring:
            await self.product.update(routes=[["link", [procuring.id]]])

        for choice in ProductVariant._fields["procurement_trigger"].choices:
            await self.variant.update(procurement_trigger=choice)
            product = await Product.filter(id=self.product.id).first()
            self.assertEqual(product.procurement_trigger, choice)

    async def test_to_stock_does_not_trigger_procurement(self):
        """To Stock product should not trigger any procurement on confirm."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        # Change product to "To Stock"
        await self.product.update(procurement_trigger="To Stock")

        transfer = await Transfer.create(
            transfer_type=self.outbound_tt,
            warehouse=self.warehouse,
            source_location=self.stock_loc,
            dest_location=self.customer_loc,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=5,
        )

        # Should confirm without raising (no procurement triggered)
        await transfer.action_confirm()
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertIn(transfer.state, ["Waiting", "Ready"])

    # NOTE: the "inbound receipts never trigger procurement even for On-Demand
    # products" guard lives in Transfer._execute_supply_procurement, but it can
    # only be exercised with an On-Demand product — which now requires a supply
    # module. It is therefore covered by the mrp/purchase On-Demand test flows,
    # not here (pure inventory can no longer create an On-Demand product).
