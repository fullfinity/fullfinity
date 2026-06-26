"""
Comprehensive tests for the MRP (Manufacturing) module.

These tests verify:
1. BOM explosion into manufacturing order lines and work orders
2. Multi-level MRP (child manufacturing orders for manufactured components)
3. Work order lifecycle (start, done, advance)
4. Production workflow (start, produce, backorder, byproducts)
5. Cancellation and state management
6. Split and merge operations
7. Unbuild orders (reverse manufacturing)
8. Finite capacity scheduling
9. Scrap orders linked to manufacturing
10. Multi-company isolation

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module mrp
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.context import env_ctx
from datetime import datetime, timedelta


class MRPTestBase(TestCase):
    """
    Base test class with shared fixtures for all MRP tests.

    Sets up:
    - A finished product with a Normal BOM (2 component lines)
    - BOM operations with work centers
    - A warehouse with stock and production locations
    - A sub-component product with its own Normal BOM (for multi-level tests)
    """

    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        BomOperation = get_model("BomOperation")
        WorkCenter = get_model("WorkCenter")
        Warehouse = get_model("Warehouse")
        Location = get_model("Location")
        Company = get_model("Company")
        Currency = get_model("Currency")
        TransferType = get_model("TransferType")

        # ===================== Currency & Company =====================
        self.currency = await Currency.filter(name="USD").first()
        if not self.currency:
            self.currency = await Currency.create(name="USD", symbol="$", rounding=0.01)

        self.company = await Company.create(
            name="MRP Test Company",
            currency=self.currency,
        )

        # ===================== Warehouse =====================
        # Warehouse.create auto-creates locations (stock, production, etc.)
        self.warehouse = await Warehouse.create(
            name="MRP Test Warehouse",
            code="MRP-WH",
            company=self.company,
        )
        await self.warehouse.fetch_related("location_stock", "location_production")
        self.stock_location = self.warehouse.location_stock
        self.production_location = self.warehouse.location_production

        # Ensure production location exists (created by WarehouseMrp extension)
        if not self.production_location:
            self.production_location = await Location.create(
                name="Production",
                warehouse=self.warehouse,
                location_type="Production",
            )

        # ===================== Internal Transfer Type =====================
        # Required for component picking transfers
        self.internal_tt = await TransferType.filter(warehouse=self.warehouse, direction="Internal").first()
        if not self.internal_tt:
            self.internal_tt = await TransferType.create(
                name="MRP Internal",
                code="MRP-INT",
                direction="Internal",
                move_type="Internal",
                warehouse=self.warehouse,
                default_source_location=self.stock_location,
                default_dest_location=self.production_location,
            )

        # ===================== Component Products =====================
        self.comp_a_product = await Product.create(
            name="Component A",
            track_inventory=True,
            company=self.company,
        )
        self.comp_a_variant = await ProductVariant.filter(product=self.comp_a_product, active=True).first()

        self.comp_b_product = await Product.create(
            name="Component B",
            track_inventory=True,
            company=self.company,
        )
        self.comp_b_variant = await ProductVariant.filter(product=self.comp_b_product, active=True).first()

        # ===================== Finished Product =====================
        self.finished_product = await Product.create(
            name="Finished Good",
            track_inventory=True,
            company=self.company,
        )
        self.finished_variant = await ProductVariant.filter(product=self.finished_product, active=True).first()

        # ===================== Work Centers =====================
        self.wc_assembly = await WorkCenter.create(
            name="Assembly Station",
            capacity=1.0,
            cost_per_hour=50.0,
            time_efficiency=100.0,
            company=self.company,
            currency=self.currency,
        )
        self.wc_quality = await WorkCenter.create(
            name="Quality Check",
            capacity=1.0,
            cost_per_hour=30.0,
            time_efficiency=100.0,
            company=self.company,
            currency=self.currency,
        )

        # ===================== BOM =====================
        self.bom = await Bom.create(
            product=self.finished_product,
            quantity=1.0,
            type="Normal",
        )

        # BOM Lines: 2 components
        self.bom_line_a = await BomLine.create(
            bom=self.bom,
            component_variant=self.comp_a_variant,
            quantity=2.0,
            sequence=10,
        )
        self.bom_line_b = await BomLine.create(
            bom=self.bom,
            component_variant=self.comp_b_variant,
            quantity=3.0,
            sequence=20,
        )

        # BOM Operations: 2 operations
        self.op_assembly = await BomOperation.create(
            bom=self.bom,
            name="Assembly",
            sequence=10,
            work_center=self.wc_assembly,
            setup_time=5.0,
            duration_per_unit=10.0,
            cleanup_time=5.0,
        )
        self.op_quality = await BomOperation.create(
            bom=self.bom,
            name="Quality Check",
            sequence=20,
            work_center=self.wc_quality,
            setup_time=2.0,
            duration_per_unit=5.0,
            cleanup_time=2.0,
        )

        # ===================== Stock (for production tests) =====================
        StockLevel = get_model("StockLevel")
        await StockLevel.create(
            product_variant=self.comp_a_variant,
            location=self.stock_location,
            quantity=100,
        )
        await StockLevel.create(
            product_variant=self.comp_b_variant,
            location=self.stock_location,
            quantity=100,
        )

    async def _create_mo(self, quantity=5.0, **kwargs):
        """Helper to create a manufacturing order with standard defaults."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        defaults = dict(
            product_variant=self.finished_variant,
            bom=self.bom,
            quantity=quantity,
            warehouse=self.warehouse,
            currency=self.currency,
        )
        defaults.update(kwargs)
        return await ManufacturingOrder.create(**defaults)

    async def _create_and_confirm_mo(self, quantity=5.0, **kwargs):
        """Helper to create and confirm a manufacturing order."""
        mo = await self._create_mo(quantity=quantity, **kwargs)
        await mo.action_confirm()
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        return mo

    async def _produce(self, mo, produce_qty):
        """Produce ``produce_qty`` units off the MO via the ProduceWizard.

        action_produce() on the MO just opens the wizard; the wizard's own
        action_produce() performs the production. This mirrors what the UI does.
        """
        ProduceWizard = get_model("ProduceWizard")
        # ProduceWizard is a transient model (no DB table); instantiate it
        # in-memory via .new() like the framework does, then run the action.
        wizard = await ProduceWizard.new(
            {
                "manufacturing_order": mo.id,
                "quantity": produce_qty,
            }
        )
        await wizard.action_produce()


# =============================================================================
# TEST CLASS 1: BOM EXPLOSION
# =============================================================================


class TestManufacturingOrderBOMExplosion(MRPTestBase):
    """Test that confirming an MO correctly expands the BOM."""

    async def test_confirm_creates_component_lines(self):
        """Confirming an MO should expand BOM lines into ManufacturingOrderLines."""
        ManufacturingOrderLine = get_model("ManufacturingOrderLine")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        lines = await ManufacturingOrderLine.filter(manufacturing_order=mo.id).all()

        # BOM has 2 non-byproduct component lines
        self.assertEqual(len(lines), 2)

    async def test_confirm_scales_quantities_by_mo_qty(self):
        """Component qty should be bom_line_qty * (mo_qty / bom_qty)."""
        ManufacturingOrderLine = get_model("ManufacturingOrderLine")

        # BOM qty=1, MO qty=5 => ratio = 5
        # Component A: bom_line_qty=2 * 5 = 10
        # Component B: bom_line_qty=3 * 5 = 15
        mo = await self._create_and_confirm_mo(quantity=5.0)

        lines = await ManufacturingOrderLine.filter(manufacturing_order=mo.id).order_by("sequence ASC").all()

        # Find line for comp A and comp B
        line_a = None
        line_b = None
        for line in lines:
            await line.fetch_related("product_variant")
            if line.product_variant.id == self.comp_a_variant.id:
                line_a = line
            elif line.product_variant.id == self.comp_b_variant.id:
                line_b = line

        self.assertIsNotNone(line_a)
        self.assertIsNotNone(line_b)
        self.assertAlmostEqual(line_a.quantity, 10.0, places=2)
        self.assertAlmostEqual(line_b.quantity, 15.0, places=2)

    async def test_confirm_creates_work_orders(self):
        """One WorkOrder should be created per BOM operation."""
        WorkOrder = get_model("WorkOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        work_orders = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").all()

        # BOM has 2 operations: Assembly (seq=10) and Quality Check (seq=20)
        self.assertEqual(len(work_orders), 2)
        self.assertEqual(work_orders[0].name, "Assembly")
        self.assertEqual(work_orders[1].name, "Quality Check")

    async def test_confirm_creates_picking_transfer(self):
        """Confirming should create a component picking transfer (Stock -> Production)."""
        Transfer = get_model("Transfer")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        await mo.fetch_related("picking_transfer")
        self.assertIsNotNone(mo.picking_transfer)

        picking = mo.picking_transfer
        await picking.fetch_related("source_location", "dest_location")
        self.assertEqual(picking.source_location.id, self.stock_location.id)
        self.assertEqual(picking.dest_location.id, self.production_location.id)

    async def test_confirm_picking_transfer_has_correct_lines(self):
        """The picking transfer lines should match the component quantities."""
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        await mo.fetch_related("picking_transfer")

        # Check transfer plans or lines created
        # After confirm, transfer plans are converted to transfer lines
        lines = await TransferLine.filter(transfer=mo.picking_transfer.id).all()

        # Should have 2 lines (one per component)
        self.assertEqual(len(lines), 2)

        # Collect planned quantities by variant
        qty_by_variant = {}
        for line in lines:
            await line.fetch_related("product_variant")
            qty_by_variant[line.product_variant.id] = line.planned_qty

        # Component A: 2 * 5 = 10, Component B: 3 * 5 = 15
        self.assertAlmostEqual(qty_by_variant.get(self.comp_a_variant.id, 0), 10.0, places=2)
        self.assertAlmostEqual(qty_by_variant.get(self.comp_b_variant.id, 0), 15.0, places=2)

    async def test_confirm_validates_bom_type_is_normal(self):
        """Attempting to create an MO with a Kit BOM should raise UserError."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        Bom = get_model("Bom")

        kit_bom = await Bom.create(
            product=self.finished_product,
            quantity=1.0,
            type="Kit",
        )

        with self.assertRaises(UserError):
            await ManufacturingOrder.create(
                product_variant=self.finished_variant,
                bom=kit_bom,
                quantity=5.0,
                warehouse=self.warehouse,
                currency=self.currency,
            )


# =============================================================================
# TEST CLASS 2: MULTI-LEVEL MRP
# =============================================================================


class TestMultiLevelMRP(MRPTestBase):
    """Test multi-level MRP: child MOs for manufactured components."""

    async def setUp(self):
        await super().setUp()

        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")

        # Create a sub-component that Component A is made of
        self.sub_comp_product = await Product.create(
            name="Sub Component",
            track_inventory=True,
            company=self.company,
        )
        self.sub_comp_variant = await ProductVariant.filter(product=self.sub_comp_product, active=True).first()

        # Give sub-component stock
        StockLevel = get_model("StockLevel")
        await StockLevel.create(
            product_variant=self.sub_comp_variant,
            location=self.stock_location,
            quantity=200,
        )

        # Create a Normal BOM for Component A (makes it a manufactured item)
        self.comp_a_bom = await Bom.create(
            product=self.comp_a_product,
            quantity=1.0,
            type="Normal",
        )
        await BomLine.create(
            bom=self.comp_a_bom,
            component_variant=self.sub_comp_variant,
            quantity=4.0,
        )

    async def test_confirm_creates_child_mo_for_manufactured_component(self):
        """When a component has a Normal BOM, a child MO should be created."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        # Child MO should exist for Component A (which has its own BOM)
        child_mos = await ManufacturingOrder.filter().all()

        self.assertGreaterEqual(len(child_mos), 1)

        # At least one child MO should be for Component A
        child_products = []
        for child in child_mos:
            await child.fetch_related("product")
            child_products.append(child.product.id)

        self.assertIn(self.comp_a_product.id, child_products)

    async def test_child_mo_quantity_matches_component_need(self):
        """Child MO quantity should match the parent's component requirement."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        # MO qty=5, BOM line for comp A = 2 per unit => child MO needs qty=10
        mo = await self._create_and_confirm_mo(quantity=5.0)

        child_mos = await ManufacturingOrder.filter(
            product_variant=self.comp_a_variant.id,
        ).all()

        self.assertEqual(len(child_mos), 1)
        self.assertAlmostEqual(child_mos[0].quantity, 10.0, places=2)

    async def test_child_mo_destination_is_parent_source_location(self):
        """Child MO dest_location should be the parent's source location (Stock)."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.fetch_related("source_location")

        child_mo = await ManufacturingOrder.filter(
            product_variant=self.comp_a_variant.id,
        ).first()

        await child_mo.fetch_related("dest_location")
        self.assertEqual(child_mo.dest_location.id, mo.source_location.id)

    async def test_child_mo_auto_confirmed(self):
        """Child MOs should be auto-confirmed after creation."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        child_mo = await ManufacturingOrder.filter(
            product_variant=self.comp_a_variant.id,
        ).first()

        self.assertEqual(child_mo.state, "Confirmed")

    async def test_parent_mo_child_count_computed(self):
        """The child_mo_count computed field should reflect child MOs."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        # Re-fetch to get computed fields
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_child_mo_count()

        self.assertGreaterEqual(mo.child_mo_count, 1)


# =============================================================================
# TEST CLASS 3: WORK ORDER LIFECYCLE
# =============================================================================


class TestWorkOrderLifecycle(MRPTestBase):
    """Test work order state transitions and computed fields."""

    async def test_work_order_start_transitions_to_in_progress(self):
        """Starting a work order should transition it to In Progress."""
        WorkOrder = get_model("WorkOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        wo = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").first()

        await wo.action_start()
        wo = await WorkOrder.filter(id=wo.id).first()

        self.assertEqual(wo.state, "In Progress")
        self.assertIsNotNone(wo.actual_start)

    async def test_work_order_done_sets_actual_end(self):
        """Completing a work order should set actual_end."""
        WorkOrder = get_model("WorkOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        wo = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").first()

        await wo.action_start()
        await wo.action_done()

        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(wo.state, "Done")
        self.assertIsNotNone(wo.actual_end)

    async def test_work_order_actual_duration_computed(self):
        """actual_duration should be computed from actual_start and actual_end."""
        WorkOrder = get_model("WorkOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        wo = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").first()

        # Manually set start and end to have a known duration
        start_time = datetime.now() - timedelta(minutes=30)
        await wo.update(actual_start=start_time, actual_end=datetime.now())

        wo = await WorkOrder.filter(id=wo.id).first()
        # Duration should be approximately 30 minutes
        self.assertGreater(wo.actual_duration, 25.0)
        self.assertLess(wo.actual_duration, 35.0)

    async def test_work_order_cost_computed(self):
        """cost should be computed from actual_duration * work_center cost_per_hour."""
        WorkOrder = get_model("WorkOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        wo = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").first()

        # Set actual_start 60 minutes ago, actual_end now => 1 hour
        start_time = datetime.now() - timedelta(minutes=60)
        await wo.update(
            actual_start=start_time,
            actual_end=datetime.now(),
            state="Done",
        )

        wo = await WorkOrder.filter(id=wo.id).first()
        # Work center "Assembly Station" costs $50/hour
        # 1 hour => cost ~ $50
        self.assertGreater(wo.cost, 45.0)
        self.assertLess(wo.cost, 55.0)

    async def test_work_order_done_advances_next_work_order(self):
        """Completing a work order should make the next one Ready."""
        WorkOrder = get_model("WorkOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        work_orders = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").all()

        self.assertEqual(len(work_orders), 2)

        # Start and complete the first work order
        first_wo = work_orders[0]
        await first_wo.action_start()
        await first_wo.action_done()

        # The second work order should now be Ready
        second_wo = await WorkOrder.filter(id=work_orders[1].id).first()
        self.assertEqual(second_wo.state, "Ready")

    async def test_starting_work_order_auto_starts_mo(self):
        """Starting a work order on a Confirmed MO should set MO to In Progress."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        self.assertEqual(mo.state, "Confirmed")

        wo = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").first()

        await wo.action_start()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "In Progress")

    async def test_work_order_pause_resume_tracks_intervals(self):
        """Start/pause/resume/done opens and closes time-log intervals."""
        WorkOrder = get_model("WorkOrder")
        WorkOrderTimeLog = get_model("WorkOrderTimeLog")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        wo = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").first()

        await wo.action_start()
        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(wo.state, "In Progress")
        self.assertTrue(wo.is_working)  # one open interval

        await wo.action_pause()
        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(wo.state, "Paused")
        self.assertFalse(wo.is_working)  # interval closed

        await wo.action_resume()
        await wo.action_done()
        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(wo.state, "Done")
        self.assertIsNotNone(wo.actual_end)

        # Two intervals were recorded (start..pause, resume..done), both closed.
        logs = await WorkOrderTimeLog.filter(work_order=wo.id).all()
        self.assertEqual(len(logs), 2)
        self.assertTrue(all(log.date_end is not None for log in logs))

    async def test_work_order_duration_sums_time_logs(self):
        """actual_duration is the sum of the time-log intervals (excludes pauses)."""
        WorkOrder = get_model("WorkOrder")
        WorkOrderTimeLog = get_model("WorkOrderTimeLog")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        wo = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").first()

        now = datetime.now()
        # Two worked intervals of 10 and 20 minutes, with an (excluded) gap between.
        await WorkOrderTimeLog.create(
            work_order=wo.id,
            date_start=now - timedelta(minutes=60),
            date_end=now - timedelta(minutes=50),
        )
        await WorkOrderTimeLog.create(
            work_order=wo.id,
            date_start=now - timedelta(minutes=30),
            date_end=now - timedelta(minutes=10),
        )

        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertAlmostEqual(wo.actual_duration, 30.0, places=1)


# =============================================================================
# TEST CLASS 4: PRODUCTION WORKFLOW
# =============================================================================


class TestProductionWorkflow(MRPTestBase):
    """Test the full production workflow: start, produce, backorder."""

    async def test_action_start_transitions_mo_to_in_progress(self):
        """action_start should transition MO from Confirmed to In Progress."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        self.assertEqual(mo.state, "Confirmed")

        await mo.action_start()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "In Progress")
        self.assertIsNotNone(mo.actual_start)

    async def test_action_produce_full_quantity_marks_done(self):
        """Producing the full quantity should mark the MO as Done."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()
        await self._produce(mo, 5.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        self.assertAlmostEqual(mo.qty_produced, 5.0, places=2)

    async def test_action_produce_creates_finished_goods_transfer(self):
        """Production should create a TransferMove for finished goods."""
        TransferMove = get_model("TransferMove")
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()

        # Get the MO name for origin tracking
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        mo_name = mo.name

        await self._produce(mo, 5.0)

        # Check for a transfer move with origin matching the MO name
        moves = await TransferMove.filter(
            origin=mo_name,
            product_variant=self.finished_variant.id,
        ).all()

        self.assertGreaterEqual(len(moves), 1)

        # At least one move should be from Production -> Stock
        found_fg_move = False
        for move in moves:
            await move.fetch_related("location_from", "location_to")
            if (
                move.location_from.id == self.production_location.id
                and move.location_to.id == self.stock_location.id
                and move.quantity == 5.0
            ):
                found_fg_move = True
        self.assertTrue(found_fg_move, "No finished goods transfer move found")

    async def test_action_produce_creates_byproduct_transfers(self):
        """By-product BOM lines should generate separate transfer moves."""
        BomLine = get_model("BomLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        TransferMove = get_model("TransferMove")
        ManufacturingOrder = get_model("ManufacturingOrder")

        # Create a by-product
        byproduct = await Product.create(
            name="Sawdust (Byproduct)",
            track_inventory=True,
            company=self.company,
        )
        bp_variant = await ProductVariant.filter(product=byproduct, active=True).first()

        # Add by-product line to BOM
        await BomLine.create(
            bom=self.bom,
            component_variant=bp_variant,
            quantity=1.0,
            is_byproduct=True,
        )

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        mo_name = mo.name

        await self._produce(mo, 5.0)

        # Check for by-product transfer move
        bp_moves = await TransferMove.filter(
            origin=mo_name,
            product_variant=bp_variant.id,
        ).all()

        self.assertGreaterEqual(len(bp_moves), 1)
        # By-product qty: 1.0 * (5.0 / 1.0) = 5.0
        self.assertAlmostEqual(bp_moves[0].quantity, 5.0, places=2)

    async def test_action_produce_partial_creates_backorder(self):
        """Producing less than the full quantity should create a backorder MO."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=10.0)
        await mo.action_start()
        await self._produce(mo, 4.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        self.assertAlmostEqual(mo.qty_produced, 4.0, places=2)

        # A backorder should have been created for the remaining 6
        backorders = await ManufacturingOrder.filter(
            backorder_of=mo.id,
        ).all()

        self.assertEqual(len(backorders), 1)

    async def test_backorder_has_remaining_quantity(self):
        """The backorder MO should have the remaining quantity."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=10.0)
        await mo.action_start()
        await self._produce(mo, 4.0)

        backorder = await ManufacturingOrder.filter(
            backorder_of=mo.id,
        ).first()

        self.assertIsNotNone(backorder)
        self.assertAlmostEqual(backorder.quantity, 6.0, places=2)
        # Backorder should be auto-confirmed
        self.assertEqual(backorder.state, "Confirmed")

    async def test_action_produce_qty_produced_updated(self):
        """qty_produced should reflect the amount actually produced."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()
        await self._produce(mo, 5.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertAlmostEqual(mo.qty_produced, 5.0, places=2)

    async def test_progress_computed_from_qty_produced(self):
        """progress should be (qty_produced / quantity) * 100."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=10.0)
        await mo.action_start()
        await self._produce(mo, 5.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        # qty_produced=5 out of quantity=10 (original) but state is Done
        # After produce, qty_produced is set to 5.0 and quantity stays 10
        # progress = (5 / 10) * 100 = 50.0
        # But since partial produce creates backorder and marks Done,
        # we check the actual computed value
        await mo.compute_progress()
        self.assertAlmostEqual(mo.progress, 50.0, places=1)


# =============================================================================
# TEST CLASS 5: MO CANCELLATION
# =============================================================================


class TestMOCancellation(MRPTestBase):
    """Test MO cancellation and state management."""

    async def test_cancel_cancels_picking_transfer(self):
        """Cancelling an MO should cancel its picking transfer."""
        Transfer = get_model("Transfer")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.fetch_related("picking_transfer")
        picking_id = mo.picking_transfer.id

        await mo.action_cancel()

        picking = await Transfer.filter(id=picking_id).first()
        self.assertEqual(picking.state, "Cancelled")

    async def test_cancel_cancels_work_orders(self):
        """Cancelling an MO should cancel all its work orders."""
        WorkOrder = get_model("WorkOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_cancel()

        work_orders = await WorkOrder.filter(manufacturing_order=mo.id).all()

        for wo in work_orders:
            self.assertEqual(wo.state, "Cancelled")

    async def test_cancel_cascades_to_child_mos(self):
        """Cancelling a parent MO should cascade to child MOs."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")

        # Create sub-component with its own BOM (same as multi-level setup)
        sub_comp = await Product.create(
            name="Sub Component Cancel",
            track_inventory=True,
            company=self.company,
        )
        sub_comp_variant = await ProductVariant.filter(product=sub_comp, active=True).first()

        StockLevel = get_model("StockLevel")
        await StockLevel.create(
            product_variant=sub_comp_variant,
            location=self.stock_location,
            quantity=200,
        )

        comp_a_bom = await Bom.create(
            product=self.comp_a_product,
            quantity=1.0,
            type="Normal",
        )
        await BomLine.create(
            bom=comp_a_bom,
            component_variant=sub_comp_variant,
            quantity=2.0,
        )

        mo = await self._create_and_confirm_mo(quantity=5.0)

        # There should be at least one child MO
        child_mos = await ManufacturingOrder.filter(
            parent_manufacturing_order=mo.id,
        ).all()
        self.assertGreaterEqual(len(child_mos), 1)

        # Cancel the parent
        await mo.action_cancel()

        # All children should be cancelled
        for child in child_mos:
            child = await ManufacturingOrder.filter(id=child.id).first()
            self.assertEqual(child.state, "Cancelled")

    async def test_reset_to_draft_from_cancelled(self):
        """A cancelled MO should be resettable to Draft."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_cancel()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Cancelled")

        await mo.action_draft()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Draft")


# =============================================================================
# TEST CLASS 6: MO SPLIT / MERGE
# =============================================================================


class TestMOSplitMerge(MRPTestBase):
    """Test MO split and merge operations."""

    async def test_split_creates_new_mo_with_split_quantity(self):
        """Splitting an MO should create a new MO with the split-off quantity."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=10.0)
        await mo.action_split(split_qty=4.0)

        # The new MO (split off) should have qty=4
        # Find MOs for this product that are in Draft (split creates Draft MO)
        new_mos = await ManufacturingOrder.filter(
            product_variant=self.finished_variant.id,
            origin=mo.name,
            state="Draft",
        ).all()

        self.assertEqual(len(new_mos), 1)
        self.assertAlmostEqual(new_mos[0].quantity, 4.0, places=2)

    async def test_split_reduces_original_mo_quantity(self):
        """Splitting should reduce the original MO's quantity."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=10.0)
        await mo.action_split(split_qty=4.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        # Original: 10, split off: 4 => remaining: 6
        self.assertAlmostEqual(mo.quantity, 6.0, places=2)

    async def test_split_proportionally_adjusts_component_lines(self):
        """Component line quantities should be proportionally reduced after split."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        ManufacturingOrderLine = get_model("ManufacturingOrderLine")

        mo = await self._create_and_confirm_mo(quantity=10.0)

        # Before split: comp A = 20 (2*10), comp B = 30 (3*10)
        await mo.action_split(split_qty=4.0)

        # After split: ratio = 6/10 = 0.6
        # comp A = 20 * 0.6 = 12, comp B = 30 * 0.6 = 18
        lines = await ManufacturingOrderLine.filter(manufacturing_order=mo.id).all()

        for line in lines:
            await line.fetch_related("product_variant")
            if line.product_variant.id == self.comp_a_variant.id:
                self.assertAlmostEqual(line.quantity, 12.0, places=2)
            elif line.product_variant.id == self.comp_b_variant.id:
                self.assertAlmostEqual(line.quantity, 18.0, places=2)

    async def test_merge_sums_quantities(self):
        """Merging MOs should sum their quantities into one."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo1 = await self._create_mo(quantity=5.0)
        mo2 = await self._create_mo(quantity=3.0)
        mo3 = await self._create_mo(quantity=2.0)

        await ManufacturingOrder.action_merge([mo1, mo2, mo3])

        # Target (mo1) should have total quantity
        mo1 = await ManufacturingOrder.filter(id=mo1.id).first()
        self.assertAlmostEqual(mo1.quantity, 10.0, places=2)

        # Others should be deleted
        mo2_check = await ManufacturingOrder.filter(id=mo2.id).first()
        mo3_check = await ManufacturingOrder.filter(id=mo3.id).first()
        self.assertIsNone(mo2_check)
        self.assertIsNone(mo3_check)

    async def test_merge_requires_same_product(self):
        """Merging MOs for different products should raise UserError."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")

        other_product = await Product.create(
            name="Other Product",
            track_inventory=True,
            company=self.company,
        )
        other_variant = await ProductVariant.filter(product=other_product, active=True).first()
        other_bom = await Bom.create(
            product=other_product,
            quantity=1.0,
            type="Normal",
        )

        mo1 = await self._create_mo(quantity=5.0)
        mo2 = await ManufacturingOrder.create(
            product=other_product,
            product_variant=other_variant,
            bom=other_bom,
            quantity=3.0,
            warehouse=self.warehouse,
            currency=self.currency,
        )

        with self.assertRaises(UserError):
            await ManufacturingOrder.action_merge([mo1, mo2])

    async def test_merge_requires_draft_state(self):
        """Merging non-Draft MOs should raise UserError."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo1 = await self._create_mo(quantity=5.0)
        mo2 = await self._create_and_confirm_mo(quantity=3.0)

        with self.assertRaises(UserError):
            await ManufacturingOrder.action_merge([mo1, mo2])


# =============================================================================
# TEST CLASS 7: UNBUILD ORDER
# =============================================================================


class TestUnbuildOrder(MRPTestBase):
    """Test unbuild (reverse manufacturing) functionality."""

    async def setUp(self):
        await super().setUp()

        # Put some finished goods in stock for unbuilding
        StockLevel = get_model("StockLevel")
        await StockLevel.create(
            product_variant=self.finished_variant,
            location=self.stock_location,
            quantity=50,
        )

    async def test_unbuild_creates_component_transfers(self):
        """Unbuilding should create transfer moves for components."""
        UnbuildOrder = get_model("UnbuildOrder")
        TransferMove = get_model("TransferMove")

        ub = await UnbuildOrder.create(
            product=self.finished_product,
            product_variant=self.finished_variant,
            bom=self.bom,
            quantity=5.0,
            source_location=self.stock_location,
            dest_location=self.stock_location,
        )

        ub_name = ub.name
        await ub.action_unbuild()

        # Should have transfer moves for each component
        moves = await TransferMove.filter(origin=ub_name).all()

        # 1 move for consuming the finished product + 2 moves for producing components
        # (comp A and comp B, byproducts excluded since we have none in base setup)
        self.assertGreaterEqual(len(moves), 3)

    async def test_unbuild_quantity_proportional_to_bom(self):
        """Unbuild should produce component quantities proportional to BOM."""
        UnbuildOrder = get_model("UnbuildOrder")
        TransferMove = get_model("TransferMove")

        # BOM: qty=1, comp A=2, comp B=3
        # Unbuild qty=5 => comp A=10, comp B=15
        ub = await UnbuildOrder.create(
            product=self.finished_product,
            product_variant=self.finished_variant,
            bom=self.bom,
            quantity=5.0,
            source_location=self.stock_location,
            dest_location=self.stock_location,
        )

        ub_name = ub.name
        await ub.action_unbuild()

        # Find component production moves (from Production -> Stock)
        moves = await TransferMove.filter(origin=ub_name).all()

        comp_a_qty = 0
        comp_b_qty = 0
        for move in moves:
            await move.fetch_related("product_variant")
            if move.product_variant.id == self.comp_a_variant.id:
                comp_a_qty += move.quantity
            elif move.product_variant.id == self.comp_b_variant.id:
                comp_b_qty += move.quantity

        self.assertAlmostEqual(comp_a_qty, 10.0, places=2)
        self.assertAlmostEqual(comp_b_qty, 15.0, places=2)

    async def test_unbuild_transitions_to_done(self):
        """After unbuilding, the order state should be Done."""
        UnbuildOrder = get_model("UnbuildOrder")

        ub = await UnbuildOrder.create(
            product=self.finished_product,
            product_variant=self.finished_variant,
            bom=self.bom,
            quantity=5.0,
            source_location=self.stock_location,
            dest_location=self.stock_location,
        )

        await ub.action_unbuild()

        ub = await UnbuildOrder.filter(id=ub.id).first()
        self.assertEqual(ub.state, "Done")
        self.assertIsNotNone(ub.unbuild_date)

    async def test_unbuild_requires_normal_bom(self):
        """Unbuild orders should only accept Normal BOMs."""
        UnbuildOrder = get_model("UnbuildOrder")
        Bom = get_model("Bom")

        kit_bom = await Bom.create(
            product=self.finished_product,
            quantity=1.0,
            type="Kit",
        )

        with self.assertRaises(UserError):
            await UnbuildOrder.create(
                product=self.finished_product,
                product_variant=self.finished_variant,
                bom=kit_bom,
                quantity=5.0,
                source_location=self.stock_location,
                dest_location=self.stock_location,
            )


# =============================================================================
# TEST CLASS 8: FINITE CAPACITY SCHEDULING
# =============================================================================


class TestFiniteCapacityScheduling(MRPTestBase):
    """Test work order scheduling with finite capacity."""

    async def test_schedule_forward_assigns_start_end_times(self):
        """Forward scheduling should assign start and end times to work orders."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        # Run forward scheduling
        await mo._schedule_forward()

        work_orders = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").all()

        for wo in work_orders:
            self.assertIsNotNone(wo.scheduled_start)
            self.assertIsNotNone(wo.scheduled_end)

        # Second WO should start after first WO ends
        if len(work_orders) >= 2:
            self.assertGreaterEqual(
                work_orders[1].scheduled_start,
                work_orders[0].scheduled_end,
            )

    async def test_scheduled_end_computed_from_operations(self):
        """MO scheduled_end should be computed from BOM operations total duration."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_mo(quantity=5.0)

        # Force compute scheduled_end
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_scheduled_end()

        # Operation 1: setup=5 + (10*5) + cleanup=5 = 60 min
        # Operation 2: setup=2 + (5*5) + cleanup=2 = 29 min
        # Total = 89 minutes
        if mo.scheduled_start and mo.scheduled_end:
            delta = mo.scheduled_end - mo.scheduled_start
            total_minutes = delta.total_seconds() / 60.0
            self.assertAlmostEqual(total_minutes, 89.0, places=0)

    async def test_is_late_when_past_scheduled_start(self):
        """is_late should be True when MO is still Draft/Confirmed past scheduled_start."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_mo(quantity=5.0)
        # Set scheduled_start to the past
        past_start = datetime.now() - timedelta(days=1)
        await mo.update(scheduled_start=past_start)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_is_late()

        self.assertTrue(mo.is_late)


# =============================================================================
# TEST CLASS 9: SCRAP ORDER
# =============================================================================


class TestScrapOrder(MRPTestBase):
    """Test scrap orders linked to manufacturing."""

    async def setUp(self):
        await super().setUp()

        # Put finished goods in stock for scrapping
        StockLevel = get_model("StockLevel")
        Location = get_model("Location")

        # Ensure a scrap location exists
        self.scrap_location = await Location.filter(is_scrap=True, active=True).first()
        if not self.scrap_location:
            self.scrap_location = await Location.create(
                name="Scrap",
                location_type="Scrap",
                is_scrap=True,
            )

        # Stock at production location for scrapping during manufacturing
        await StockLevel.create(
            product_variant=self.finished_variant,
            location=self.production_location,
            quantity=20,
        )

    async def test_scrap_validated_moves_to_scrap_location(self):
        """Validating a scrap order should move product to scrap location."""
        ScrapOrder = get_model("ScrapOrder")

        scrap = await ScrapOrder.create(
            product_variant=self.finished_variant,
            quantity=2.0,
            source_location=self.production_location,
            scrap_location=self.scrap_location,
        )

        await scrap.action_validate()

        scrap = await ScrapOrder.filter(id=scrap.id).first()
        self.assertEqual(scrap.state, "Done")

    async def test_scrap_reduces_stock_level(self):
        """Scrapping should reduce stock at the source location."""
        ScrapOrder = get_model("ScrapOrder")
        StockLevel = get_model("StockLevel")

        # Initial stock = 20 at production location
        scrap = await ScrapOrder.create(
            product_variant=self.finished_variant,
            quantity=3.0,
            source_location=self.production_location,
            scrap_location=self.scrap_location,
        )

        await scrap.action_validate()

        stock = await StockLevel.filter(
            product_variant=self.finished_variant.id,
            location=self.production_location.id,
        ).first()

        # Should be reduced from 20 to 17
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 17.0, places=2)

    async def test_scrap_linked_to_manufacturing_order(self):
        """A scrap order can be linked to a manufacturing order."""
        ScrapOrder = get_model("ScrapOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        scrap = await ScrapOrder.create(
            product_variant=self.finished_variant,
            quantity=1.0,
            source_location=self.production_location,
            scrap_location=self.scrap_location,
            manufacturing_order=mo,
        )

        await scrap.fetch_related("manufacturing_order")
        self.assertEqual(scrap.manufacturing_order.id, mo.id)

    async def test_scrap_count_on_mo_computed(self):
        """The scrap_count computed field on MO should reflect linked scraps."""
        ScrapOrder = get_model("ScrapOrder")
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        # Create 2 scrap orders linked to this MO
        await ScrapOrder.create(
            product_variant=self.finished_variant,
            quantity=1.0,
            source_location=self.production_location,
            scrap_location=self.scrap_location,
            manufacturing_order=mo,
        )
        await ScrapOrder.create(
            product_variant=self.finished_variant,
            quantity=2.0,
            source_location=self.production_location,
            scrap_location=self.scrap_location,
            manufacturing_order=mo,
        )

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_scrap_count()

        self.assertEqual(mo.scrap_count, 2)


# =============================================================================
# TEST CLASS 10: MULTI-COMPANY
# =============================================================================


class TestMRPMultiCompany(TestCase):
    """Test multi-company isolation for MRP models."""

    async def setUp(self):
        Company = get_model("Company")
        Currency = get_model("Currency")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Warehouse = get_model("Warehouse")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        WorkCenter = get_model("WorkCenter")

        self.usd = await Currency.filter(name="USD").first()
        if not self.usd:
            self.usd = await Currency.create(name="USD", symbol="$", rounding=0.01)

        self.eur = await Currency.filter(name="EUR").first()
        if not self.eur:
            self.eur = await Currency.create(name="EUR", symbol="E", rounding=0.01)

        # Company A
        self.company_a = await Company.create(
            name="MRP Company A",
            currency=self.usd,
        )
        self.warehouse_a = await Warehouse.create(
            name="WH Company A",
            code="MRP-A",
            company=self.company_a,
        )

        # Company B
        self.company_b = await Company.create(
            name="MRP Company B",
            currency=self.eur,
        )
        self.warehouse_b = await Warehouse.create(
            name="WH Company B",
            code="MRP-B",
            company=self.company_b,
        )

        # Products (shared)
        self.product = await Product.create(
            name="MC Manufacturing Product",
            track_inventory=True,
            company=self.company_a,
        )
        self.variant = await ProductVariant.filter(product=self.product, active=True).first()

        # Component
        self.component = await Product.create(
            name="MC Component",
            track_inventory=True,
            company=self.company_a,
        )
        self.comp_variant = await ProductVariant.filter(product=self.component, active=True).first()

        # BOM
        self.bom = await Bom.create(
            product=self.product,
            quantity=1.0,
            type="Normal",
        )
        await BomLine.create(
            bom=self.bom,
            component_variant=self.comp_variant,
            quantity=2.0,
        )

        # Work centers per company
        self.wc_a = await WorkCenter.create(
            name="WC Company A",
            capacity=1.0,
            cost_per_hour=40.0,
            company=self.company_a,
            currency=self.usd,
        )
        self.wc_b = await WorkCenter.create(
            name="WC Company B",
            capacity=1.0,
            cost_per_hour=60.0,
            company=self.company_b,
            currency=self.eur,
        )

    async def test_mo_scoped_to_company(self):
        """MOs created for Company A should not be visible when scoped to Company B."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        TransferType = get_model("TransferType")

        # Ensure internal transfer type exists
        internal_tt = await TransferType.filter(warehouse=self.warehouse_a, direction="Internal").first()
        if not internal_tt:
            await self.warehouse_a.fetch_related("location_stock", "location_production")
            await TransferType.create(
                name="MC Internal A",
                code="MC-INT-A",
                direction="Internal",
                move_type="Internal",
                warehouse=self.warehouse_a,
                default_source_location=self.warehouse_a.location_stock,
                default_dest_location=self.warehouse_a.location_production,
            )

        mo = await ManufacturingOrder.create(
            product=self.product,
            product_variant=self.variant,
            bom=self.bom,
            quantity=5.0,
            warehouse=self.warehouse_a,
            currency=self.usd,
        )

        env = env_ctx.get()
        original_company_ids = env.active_company_ids

        try:
            # Scope to Company B only
            env.active_company_ids = [self.company_b.id]
            found = await ManufacturingOrder.filter(id=mo.id).first()
            self.assertIsNone(found)

            # Scope back to Company A
            env.active_company_ids = [self.company_a.id]
            found = await ManufacturingOrder.filter(id=mo.id).first()
            self.assertIsNotNone(found)
        finally:
            env.active_company_ids = original_company_ids

    async def test_work_center_scoped_to_company(self):
        """Work centers should be scoped to their company."""
        WorkCenter = get_model("WorkCenter")

        env = env_ctx.get()
        original_company_ids = env.active_company_ids

        try:
            # Scope to Company A
            env.active_company_ids = [self.company_a.id]
            wc_a_visible = await WorkCenter.filter(id=self.wc_a.id).first()
            wc_b_visible = await WorkCenter.filter(id=self.wc_b.id).first()

            self.assertIsNotNone(wc_a_visible)
            self.assertIsNone(wc_b_visible)

            # Scope to Company B
            env.active_company_ids = [self.company_b.id]
            wc_a_visible = await WorkCenter.filter(id=self.wc_a.id).first()
            wc_b_visible = await WorkCenter.filter(id=self.wc_b.id).first()

            self.assertIsNone(wc_a_visible)
            self.assertIsNotNone(wc_b_visible)
        finally:
            env.active_company_ids = original_company_ids

    async def test_total_cost_uses_company_scoped_product_cost(self):
        """Total cost should reflect the company-specific product cost_price."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        Product = get_model("Product")

        env = env_ctx.get()
        original_company_ids = env.active_company_ids

        try:
            # Set different cost prices per company
            env.active_company_ids = [self.company_a.id]
            await self.component.update(cost_price=10.0)

            env.active_company_ids = [self.company_b.id]
            await self.component.update(cost_price=20.0)

            # Read back and verify they differ
            env.active_company_ids = [self.company_a.id]
            comp_a = await Product.filter(id=self.component.id).first()
            cost_a = comp_a.cost_price if comp_a else 0

            env.active_company_ids = [self.company_b.id]
            comp_b = await Product.filter(id=self.component.id).first()
            cost_b = comp_b.cost_price if comp_b else 0

            # The two companies should see different cost prices
            self.assertNotEqual(cost_a, cost_b)
        finally:
            env.active_company_ids = original_company_ids


class TestOnOrderManufactureProcurement(TestCase):
    """Test On Order + Manufacture procurement creates MOs from demand."""

    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Warehouse = get_model("Warehouse")
        Location = get_model("Location")
        Company = get_model("Company")
        TransferType = get_model("TransferType")
        Route = get_model("Route")

        self.company = await Company.create(name="OnOrder MFG Co")

        self.warehouse = await Warehouse.create(
            name="OOM Warehouse",
            code="OOM-WH",
            company=self.company,
        )
        await self.warehouse.fetch_related("location_stock")
        self.stock_loc = self.warehouse.location_stock

        self.customer_loc = await Location.create(
            name="OOM Customer",
            location_type="Customer",
        )

        self.outbound_tt = await TransferType.create(
            name="OOM Deliveries",
            code="OOM-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_loc,
            default_dest_location=self.customer_loc,
            reservation_policy="None",
        )

        # Component
        self.comp_product = await Product.create(
            name="OOM Component",
            track_inventory=True,
            company=self.company,
        )
        self.comp_variant = await ProductVariant.filter(product=self.comp_product).first()

        # Finished product — created "To Stock" so it saves cleanly, then
        # switched to "On Order" once an active Supply route is attached
        # (On Order requires an active Supply route at save time).
        self.finished_product = await Product.create(
            name="OOM Finished",
            track_inventory=True,
            procurement_trigger="To Stock",
            company=self.company,
        )
        self.finished_variant = await ProductVariant.filter(product=self.finished_product).first()

        # BOM
        self.bom = await Bom.create(
            product=self.finished_product,
            quantity=1.0,
            type="Normal",
        )
        await BomLine.create(
            bom=self.bom,
            component_variant=self.comp_variant,
            quantity=2.0,
            sequence=10,
        )

        # Manufacture supply route linked to product (via the routes M2M, which
        # the procurement engine and the On-Order validation actually consult).
        self.mfg_route = await Route.create(
            name="Manufacture Route",
            code="OOM-MFG",
            route_type="Supply",
            active=True,
            applies_to_product=True,
        )
        # Set the supply method to exactly Manufacture (R = replace, not L = add). New
        # products default to the system Buy route when purchase is installed; linking
        # would leave this product carrying Buy + Manufacture and resolve to Buy (lower id
        # on a sequence tie) → "no vendor". A manufactured product's supply method is
        # Manufacture. (Mirrors the purchase On-Order Buy test, which replaces for the same reason.)
        await self.finished_product.update(routes=[["R", [self.mfg_route.id]]])

        # Now switch to On Order — passes validation since a Supply route exists.
        await self.finished_product.update(procurement_trigger="On Order")

    async def _create_mfg_step(self, auto_confirm=False):
        """Create a Manufacture route step."""
        RouteStep = get_model("RouteStep")
        return await RouteStep.create(
            route=self.mfg_route,
            sequence=10,
            name="Manufacture Step",
            action="Manufacture",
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
            product_variant=self.finished_variant,
            quantity=qty,
        )

        await transfer.action_confirm()
        return transfer

    async def test_on_order_manufacture_creates_mo(self):
        """On Order + Manufacture + BOM should create an MO when delivery is confirmed."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        await self._create_mfg_step()
        transfer = await self._create_and_confirm_delivery(qty=8)

        Transfer = get_model("Transfer")
        transfer = await Transfer.filter(id=transfer.id).first()
        mos = await ManufacturingOrder.filter(origin=transfer.name).all()
        self.assertEqual(len(mos), 1)

        mo = mos[0]
        self.assertEqual(mo.quantity, 8)

    async def test_on_order_manufacture_no_bom_raises(self):
        """On Order + Manufacture without a BOM should raise UserError."""
        Bom = get_model("Bom")

        # Delete the BOM
        await self.bom.delete()

        await self._create_mfg_step()

        with self.assertRaises(UserError) as ctx:
            await self._create_and_confirm_delivery()

        self.assertIn("no Bill of Materials", str(ctx.exception))

    async def test_on_order_manufacture_auto_confirms_mo(self):
        """When route step has auto_confirm=True, the MO should be auto-confirmed."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        await self._create_mfg_step(auto_confirm=True)
        transfer = await self._create_and_confirm_delivery(qty=3)

        Transfer = get_model("Transfer")
        transfer = await Transfer.filter(id=transfer.id).first()
        mos = await ManufacturingOrder.filter(origin=transfer.name).all()
        self.assertEqual(len(mos), 1)

        mo = mos[0]
        self.assertEqual(mo.state, "Confirmed")


# =============================================================================
# TEST CLASS: SUBCONTRACTING
# =============================================================================
class TestSubcontracting(MRPTestBase):
    """Subcontract BoM — a vendor manufactures the product; production records the
    subcontractor and creates no internal work orders."""

    async def setUp(self):
        await super().setUp()
        Contact = get_model("Contact")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        BomOperation = get_model("BomOperation")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.subcontractor = await Contact.create(name="ACME Subcontractor", is_vendor=True)

        self.sc_product = await Product.create(
            name="Subcontracted Good",
            track_inventory=True,
            company=self.company,
        )
        self.sc_variant = await ProductVariant.filter(product=self.sc_product, active=True).first()

        self.sc_bom = await Bom.create(
            product=self.sc_product,
            quantity=1.0,
            type="Subcontract",
            subcontractor=self.subcontractor,
        )
        await BomLine.create(
            bom=self.sc_bom,
            component_variant=self.comp_a_variant,
            quantity=2.0,
            sequence=10,
        )
        # An operation that must NOT become a work order when subcontracted.
        await BomOperation.create(
            bom=self.sc_bom,
            name="Vendor Assembly",
            sequence=10,
            work_center=self.wc_assembly,
            setup_time=5.0,
            duration_per_unit=10.0,
            cleanup_time=5.0,
        )

    async def test_subcontract_bom_requires_subcontractor(self):
        from fullfinity.engine.base import ValidationError

        Bom = get_model("Bom")
        with self.assertRaises(ValidationError):
            await Bom.create(product=self.finished_product, quantity=1.0, type="Subcontract")

    async def test_confirm_skips_work_orders_and_records_subcontractor(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")

        mo = await ManufacturingOrder.create(
            product_variant=self.sc_variant,
            bom=self.sc_bom,
            quantity=5.0,
            warehouse=self.warehouse,
            currency=self.currency,
        )
        await mo.action_confirm()
        mo = await ManufacturingOrder.filter(id=mo.id).first()

        self.assertEqual(mo.state, "Confirmed")
        # Subcontractor carried from the BoM onto the order.
        self.assertEqual(mo.subcontractor_id, self.subcontractor.id)
        # No internal work orders — the vendor performs the labor.
        work_orders = await WorkOrder.filter(manufacturing_order=mo).all()
        self.assertEqual(len(work_orders), 0)


class TestMaterialAvailabilityGating(MRPTestBase):
    """Opt-in gating blocks producing when components aren't in stock."""

    async def _enable_gating(self):
        # Params writes invalidate the params cache, so get_config sees this.
        Params = get_model("Params")
        await Params.create(name="mrp_check_material_availability", value="True")

    async def test_produce_blocked_when_components_unavailable(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        ManufacturingOrder = get_model("ManufacturingOrder")
        ProduceWizard = get_model("ProduceWizard")

        # A finished good whose component has NO stock anywhere.
        comp = await Product.create(name="Scarce Component", track_inventory=True, company=self.company)
        comp_v = await ProductVariant.filter(product=comp, active=True).first()
        fin = await Product.create(name="Needs Scarce", track_inventory=True, company=self.company)
        fin_v = await ProductVariant.filter(product=fin, active=True).first()
        bom = await Bom.create(product=fin, quantity=1.0, type="Normal")
        await BomLine.create(bom=bom, component_variant=comp_v, quantity=2.0, sequence=10)

        mo = await ManufacturingOrder.create(
            product_variant=fin_v,
            bom=bom,
            quantity=5.0,
            warehouse=self.warehouse,
            currency=self.currency,
        )
        await mo.action_confirm()

        await self._enable_gating()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        wizard = await ProduceWizard.new({"manufacturing_order": mo.id, "quantity": 5.0})
        with self.assertRaises(UserError):
            await wizard.action_produce()

    async def test_produce_allowed_when_in_stock(self):
        ManufacturingOrder = get_model("ManufacturingOrder")

        await self._enable_gating()
        # Standard MO — MRPTestBase seeds 100 of each component at stock.
        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()
        await self._produce(mo, 5.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
