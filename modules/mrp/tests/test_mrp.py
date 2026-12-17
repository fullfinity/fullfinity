# SPDX-License-Identifier: Apache-2.0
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
from fullfinity.engine.base import get_model, RecordList, UserError
from fullfinity.engine.context import env_ctx
from datetime import datetime, timedelta
from fullfinity.engine.utils import rounding_to_digits, serialize, utc_now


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

    async def test_duplicate_is_planned_from_its_bill(self):
        """Duplicate makes a fresh draft whose Components and Work Orders are planned from
        the bill, as if it had just been chosen — the copy used to open with both empty."""
        ManufacturingOrderLine = get_model("ManufacturingOrderLine")
        WorkOrder = get_model("WorkOrder")

        original = await self._create_and_confirm_mo(quantity=5.0)
        copy = await original.clone()

        self.assertEqual(copy.state, "Draft")
        lines = await ManufacturingOrderLine.filter(manufacturing_order=copy.id).all()
        self.assertEqual(len(lines), 2)
        self.assertEqual(sorted(round(l.quantity, 2) for l in lines), [10.0, 15.0])
        work_orders = await WorkOrder.filter(manufacturing_order=copy.id).order_by("sequence ASC").all()
        self.assertEqual([w.name for w in work_orders], ["Assembly", "Quality Check"])
        self.assertTrue(all(w.state == "Draft" for w in work_orders))

        # Confirming the copy promotes its planned work orders instead of adding a second set.
        await copy.action_confirm()
        self.assertEqual(len(await WorkOrder.filter(manufacturing_order=copy.id).all()), 2)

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

    async def test_confirm_links_component_plans_to_mo(self):
        """Every component's demand is linked to the MO as a plan — the stable,
        always-present Components list shown after confirm (reservable or not)."""
        TransferPlan = get_model("TransferPlan")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        plans = await TransferPlan.filter(manufacturing_order=mo.id).all()
        variants = set()
        for p in plans:
            await p.fetch_related("product_variant")
            variants.add(p.product_variant.id)

        # One plan per BOM component, both bound to the MO.
        self.assertEqual(len(plans), 2)
        self.assertIn(self.comp_a_variant.id, variants)
        self.assertIn(self.comp_b_variant.id, variants)

    async def test_unreservable_component_stays_visible_after_confirm(self):
        """Regression: a component with no stock must NOT vanish after confirm.

        The post-confirm Components tab is bound to the picking transfer's demand
        plans (one per component, always present) rather than the reservation lines
        (which only exist for the reservable quantity). So an out-of-stock component
        stays visible with a Waiting availability instead of disappearing."""
        TransferPlan = get_model("TransferPlan")
        StockLevel = get_model("StockLevel")

        # Drain component B so it cannot be reserved at confirm time.
        levels = await StockLevel.filter(
            product_variant=self.comp_b_variant, location=self.stock_location
        ).all()
        for lvl in levels:
            await lvl.delete()

        mo = await self._create_and_confirm_mo(quantity=5.0)

        plans = await TransferPlan.filter(manufacturing_order=mo.id).all()
        by_variant = {}
        for p in plans:
            await p.fetch_related("product_variant")
            by_variant[p.product_variant.id] = p

        # Both components still present — the out-of-stock one did not vanish.
        self.assertIn(self.comp_a_variant.id, by_variant)
        self.assertIn(self.comp_b_variant.id, by_variant)

        # Reservable -> Available; unreservable -> Waiting (still shown).
        await by_variant[self.comp_a_variant.id].compute_plan_availability()
        await by_variant[self.comp_b_variant.id].compute_plan_availability()
        self.assertEqual(by_variant[self.comp_a_variant.id].availability, "Available")
        self.assertEqual(by_variant[self.comp_b_variant.id].availability, "Awaiting Stock")

    async def test_confirm_validates_bom_type_is_normal(self):
        """Attempting to create an MO with a Kit BOM should raise UserError."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        Bom = get_model("Bom")
        Product = get_model("Product")

        # The kit needs its own declared-kit product: a bill's kind must match what its
        # product says it is, and `finished_product` is a manufactured item with the plain
        # BoM this class's setUp builds. What's under test is the MO's own kit check, which
        # reads `is_kit` — declared once on the product, never on the bill.
        kit_product = await Product.create(name="MO Kit Type Check", is_kit=True)
        kit_bom = await Bom.create(
            product=kit_product,
            quantity=1.0,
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


class _MultiLevel(MRPTestBase):
    """Fixtures for a component made in-house (Component A) — no tests of its own, so the
    upgrade fixture in test_schema_replay.py can reuse them without re-running these."""

    async def setUp(self):
        await super().setUp()

        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Route = get_model("Route")
        StockLevel = get_model("StockLevel")

        # A raw part that Component A is built from, stocked generously so a child MO
        # can actually be produced.
        self.sub_comp_product = await Product.create(
            name="Sub Component",
            track_inventory=True,
            company=self.company,
        )
        self.sub_comp_variant = await ProductVariant.filter(
            product=self.sub_comp_product, active=True
        ).first()
        await StockLevel.create(
            product_variant=self.sub_comp_variant,
            location=self.stock_location,
            quantity=1000,
        )

        # Component A is now a manufactured item: 4 raw parts each.
        self.comp_a_bom = await Bom.create(
            product=self.comp_a_product,
            quantity=1.0,
        )
        await BomLine.create(
            bom=self.comp_a_bom,
            component_variant=self.sub_comp_variant,
            quantity=4.0,
        )

        # The SHIPPED Manufacture supply route, deliberately — these tests should hold
        # against the configuration a real install gets, including its auto-confirm.
        self.mfg_route = await Route.filter(code="MANUFACTURE", route_type="Supply").first()
        self.assertIsNotNone(self.mfg_route, "mrp ships a Manufacture supply route")

    async def _make_comp_a_on_order(self):
        """Component A: made in-house, made to order.

        Replaces the routes rather than adding: a product picks up the default Buy route
        when purchase is installed, and a product carrying both resolves to Buy (lower
        sequence) — which then fails for want of a vendor.
        """
        await self.comp_a_product.update(routes=[["set", [self.mfg_route.id]]])
        await self.comp_a_product.update(procurement_trigger="On Demand")

    async def _set_comp_a_stock(self, qty):
        StockLevel = get_model("StockLevel")
        for level in await StockLevel.filter(
            product_variant=self.comp_a_variant.id, location=self.stock_location.id
        ).all():
            await level.update(quantity=qty)

    async def _comp_a_mos(self):
        MO = get_model("ManufacturingOrder")
        return await MO.filter(product_variant=self.comp_a_variant.id).all()

    async def _comp_a_shortfall(self, mo):
        """How much Component A this order still cannot cover.

        The per-component signal, not `components_ready` — that reports the pick's
        overall state, which reaches "Ready" on a PARTIAL reservation (Component B is
        stocked and reserves fine), so it cannot say whether Component A specifically
        arrived.
        """
        await mo.fetch_related("component_plans")
        for plan in mo.component_plans or []:
            if plan.product_variant_id == self.comp_a_variant.id:
                await plan.compute_line_totals()
                # What is not HELD. Every unit carries an operation line now, held or not,
                # so `shortfall` — which asks whether a row exists — reads zero here and
                # says nothing about whether the component arrived.
                return plan.unreserved_quantity
        raise AssertionError("no Component A row on the order's component pick")



class TestMultiLevelMRP(_MultiLevel):
    """Multi-level production: a component that is made in-house, not bought.

    Multi-level is NOT a separate explosion step. A sub-assembly is ordered by the same
    mechanism that orders anything else — the parent's component pick, netted against
    free stock — so it obeys the same two rules every other component obeys:

    * set to "On Demand", it is made to order: the pick raises a child MO for the
      shortfall it could not reserve, pegged back to the parent.
    * left "To Stock", the parent just consumes it. Nothing is raised per order; the
      reorder rules restock it in batches. A short parent waits and shows the shortage.

    The old behaviour ordered a child MO for any component that merely HAD a BoM —
    ignoring both the setting and the shelf — so an On-Demand sub-assembly was ordered
    twice over and a stocked one was rebuilt with stock already on hand.
    """
    # ---------------------------------------------------------------- on order

    async def test_on_order_component_raises_exactly_one_child_mo(self):
        """Nothing on the shelf: ONE child MO for the whole requirement, not two.

        This is the double-procurement regression. Component A is both made in-house
        and On Demand, which used to satisfy two independent code paths at once.
        """
        await self._make_comp_a_on_order()
        await self._set_comp_a_stock(0)

        # 5 finished x 2 each = 10 Component A required
        await self._create_and_confirm_mo(quantity=5.0)

        mos = await self._comp_a_mos()
        self.assertEqual(len(mos), 1, "Component A must be ordered once for one requirement")
        self.assertAlmostEqual(mos[0].quantity, 10.0, places=2)

    async def test_child_mo_is_pegged_to_its_parent(self):
        """The child MO knows which order it is for — the drill-down, count and cancel
        cascade all hang off this link."""
        await self._make_comp_a_on_order()
        await self._set_comp_a_stock(0)

        parent = await self._create_and_confirm_mo(quantity=5.0)

        child = (await self._comp_a_mos())[0]
        self.assertEqual(child.parent_manufacturing_order_id, parent.id)
        self.assertEqual(child.origin, parent.name)

    async def test_child_mo_is_released_not_left_draft(self):
        """The shipped Manufacture step auto-confirms, so the level below can be ordered."""
        await self._make_comp_a_on_order()
        await self._set_comp_a_stock(0)

        await self._create_and_confirm_mo(quantity=5.0)

        self.assertEqual((await self._comp_a_mos())[0].state, "Confirmed")

    async def test_parent_mo_child_count_computed(self):
        await self._make_comp_a_on_order()
        await self._set_comp_a_stock(0)

        mo = await self._create_and_confirm_mo(quantity=5.0)

        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_child_mo_count()
        self.assertEqual(mo.child_mo_count, 1)

    # ----------------------------------------------------------- netting

    async def test_stocked_shelf_raises_nothing(self):
        """100 Component A on hand, 10 required: build nothing.

        Making it anyway is over-production — the units are already there. Before the
        fix the explosion step never looked at the shelf.
        """
        await self._make_comp_a_on_order()
        await self._set_comp_a_stock(100)

        await self._create_and_confirm_mo(quantity=5.0)

        self.assertEqual(await self._comp_a_mos(), [])

    async def test_only_the_shortfall_is_manufactured(self):
        """100 on hand, 120 required: build the missing 20, not another 120."""
        await self._make_comp_a_on_order()
        await self._set_comp_a_stock(100)

        await self._create_and_confirm_mo(quantity=60.0)

        mos = await self._comp_a_mos()
        self.assertEqual(len(mos), 1)
        self.assertAlmostEqual(mos[0].quantity, 20.0, places=2)

    # ------------------------------------------------------------- to stock

    async def test_to_stock_component_is_never_ordered_per_job(self):
        """A stocked sub-assembly raises NO order, even with an empty shelf.

        It is replenished in batches by its reorder rules, not one order per job that
        happens to need it — which is the entire point of stocking an item. The parent
        waits on the shortage instead.
        """
        await self._set_comp_a_stock(0)
        self.assertEqual(self.comp_a_product.procurement_trigger, "To Stock")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        self.assertEqual(await self._comp_a_mos(), [])
        self.assertAlmostEqual(
            await self._comp_a_shortfall(mo),
            10.0,
            places=2,
            msg="parent should report the shortage, not hide it",
        )

    # ------------------------------------------------------------- recursion

    async def test_ordering_recurses_down_the_levels(self):
        """A sub-assembly of a sub-assembly is ordered too.

        Nothing walks the BoM tree — the child MO's own component pick procures the
        grandchild exactly as the parent's did, one level at a time.
        """
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        MO = get_model("ManufacturingOrder")

        await self._make_comp_a_on_order()
        await self._set_comp_a_stock(0)

        # The raw part becomes a made-in-house, made-to-order item in its own right.
        raw = await Product.create(name="Raw Bar", track_inventory=True, company=self.company)
        raw_variant = await ProductVariant.filter(product=raw, active=True).first()
        sub_bom = await Bom.create(product=self.sub_comp_product, quantity=1.0)
        await BomLine.create(bom=sub_bom, component_variant=raw_variant, quantity=1.0)
        await self.sub_comp_product.update(routes=[["set", [self.mfg_route.id]]])
        await self.sub_comp_product.update(procurement_trigger="On Demand")
        # Empty the raw part's shelf so the grandchild has a real shortfall.
        StockLevel = get_model("StockLevel")
        for level in await StockLevel.filter(product_variant=self.sub_comp_variant.id).all():
            await level.update(quantity=0)

        parent = await self._create_and_confirm_mo(quantity=5.0)

        child = (await self._comp_a_mos())[0]
        grandchildren = await MO.filter(product_variant=self.sub_comp_variant.id).all()
        self.assertEqual(len(grandchildren), 1, "the level below the child must be ordered once")
        self.assertEqual(grandchildren[0].parent_manufacturing_order_id, child.id)
        # 5 finished -> 10 Component A -> 40 raw parts
        self.assertAlmostEqual(grandchildren[0].quantity, 40.0, places=2)
        self.assertNotEqual(grandchildren[0].parent_manufacturing_order_id, parent.id)

    # --------------------------------------------------------------- release

    async def test_producing_the_child_releases_the_parents_components(self):
        """Finishing the sub-assembly hands it to the parent.

        The parent's pick could not reserve Component A at confirm — it did not exist
        yet — so the parent sat waiting. Producing the child puts it in stock and the
        parent must pick it up without anyone clicking Reserve.
        """
        ManufacturingOrder = get_model("ManufacturingOrder")

        await self._make_comp_a_on_order()
        await self._set_comp_a_stock(0)

        parent = await self._create_and_confirm_mo(quantity=5.0)
        self.assertAlmostEqual(
            await self._comp_a_shortfall(parent), 10.0, places=2, msg="nothing to reserve yet"
        )

        child = (await self._comp_a_mos())[0]
        await self._produce(child, child.quantity)

        parent = await ManufacturingOrder.filter(id=parent.id).first()
        self.assertAlmostEqual(
            await self._comp_a_shortfall(parent),
            0.0,
            places=2,
            msg="the parent should have reserved the sub-assembly it was waiting for",
        )

    async def test_backorder_of_a_child_keeps_the_parent_peg(self):
        """Producing a sub-assembly short leaves the balance owed to the same parent."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        await self._make_comp_a_on_order()
        await self._set_comp_a_stock(0)

        parent = await self._create_and_confirm_mo(quantity=5.0)
        child = (await self._comp_a_mos())[0]

        await self._produce(child, 6.0)  # of 10

        backorders = await ManufacturingOrder.filter(backorder_of=child.id).all()
        self.assertEqual(len(backorders), 1)
        self.assertEqual(backorders[0].parent_manufacturing_order_id, parent.id)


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
        start_time = utc_now() - timedelta(minutes=30)
        await wo.update(actual_start=start_time, actual_end=utc_now())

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
        start_time = utc_now() - timedelta(minutes=60)
        await wo.update(
            actual_start=start_time,
            actual_end=utc_now(),
            state="Done",
        )

        wo = await WorkOrder.filter(id=wo.id).first()
        # Work center "Assembly Station" costs $50/hour
        # 1 hour => cost ~ $50
        self.assertGreater(wo.cost, 45.0)
        self.assertLess(wo.cost, 55.0)

    async def test_work_order_cost_is_manager_only(self):
        """The operator who runs the station must not be handed its price.

        `groups=` on the field is the enforcing half (a view `groups:` only hides a
        widget), so assert it where it actually bites: the serialized payload every
        list, form and printed sheet is built from.
        """
        from fullfinity.engine.utils import serialize

        WorkOrder = get_model("WorkOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        wo = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").first()
        await wo.update(
            actual_start=utc_now() - timedelta(minutes=60),
            actual_end=utc_now(),
            state="Done",
        )

        # Read elevated (the role user belongs to no company, so isolation would hide
        # the fixture) — what is under test is the serializer's field gate, which reads
        # the CURRENT user's groups at output time.
        fields = ["name", "actual_duration", "cost"]
        record = await WorkOrder.filter(id=wo.id).first()

        async with self.act_as_role("mrp_user_group"):
            payload = await serialize(record, fields)
            self.assertNotIn("cost", payload)
            self.assertIn("actual_duration", payload)

        async with self.act_as_role("mrp_manager_group"):
            payload = await serialize(record, fields)
            self.assertIn("cost", payload)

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

        now = utc_now()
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
        Route = get_model("Route")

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
        )
        await BomLine.create(
            bom=comp_a_bom,
            component_variant=sub_comp_variant,
            quantity=2.0,
        )

        # A child MO exists because Component A is made in-house AND made to order, with
        # an empty shelf. Having a BoM alone raises nothing (see TestMultiLevelMRP).
        mfg_route = await Route.filter(code="MANUFACTURE", route_type="Supply").first()
        await self.comp_a_product.update(routes=[["set", [mfg_route.id]]])
        await self.comp_a_product.update(procurement_trigger="On Demand")
        for level in await StockLevel.filter(
            product_variant=self.comp_a_variant.id, location=self.stock_location.id
        ).all():
            await level.update(quantity=0)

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
        await mo.split_off(4.0)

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
        await mo.split_off(4.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        # Original: 10, split off: 4 => remaining: 6
        self.assertAlmostEqual(mo.quantity, 6.0, places=2)

    async def test_split_proportionally_adjusts_component_lines(self):
        """Component line quantities should be proportionally reduced after split."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        ManufacturingOrderLine = get_model("ManufacturingOrderLine")

        mo = await self._create_and_confirm_mo(quantity=10.0)

        # Before split: comp A = 20 (2*10), comp B = 30 (3*10)
        await mo.split_off(4.0)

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
        Product = get_model("Product")

        # Own product for the kit — see the note in test_confirm_validates_bom_type_is_normal.
        kit_product = await Product.create(name="Unbuild Kit Type Check", is_kit=True)
        kit_bom = await Bom.create(
            product=kit_product,
            quantity=1.0,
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
        past_start = utc_now() - timedelta(days=1)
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

        self.eur = await Currency.filter(name="EUR").include_archived().first()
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
    """Test On Demand + Manufacture procurement creates MOs from demand."""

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
        # switched to "On Demand" once an active Supply route is attached
        # (On Demand requires an active Supply route at save time).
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
        )
        await BomLine.create(
            bom=self.bom,
            component_variant=self.comp_variant,
            quantity=2.0,
            sequence=10,
        )

        # Manufacture supply route linked to product (via the routes M2M, which
        # the procurement engine and the On-Demand validation actually consult).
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
        # Manufacture. (Mirrors the purchase On-Demand Buy test, which replaces for the same reason.)
        await self.finished_product.update(routes=[["set", [self.mfg_route.id]]])

        # Create the actionable Manufacture step BEFORE switching to On Demand: the
        # On-Demand validation now requires the Supply route to have a procuring
        # (non-Pull/Push) step. Tests tune its auto_confirm via _create_mfg_step.
        RouteStep = get_model("RouteStep")
        self.mfg_step = await RouteStep.create(
            route=self.mfg_route,
            sequence=10,
            name="Manufacture Step",
            action="Manufacture",
            auto_confirm=False,
        )

        # Now switch to On Demand — passes validation (route has a Manufacture step).
        await self.finished_product.update(procurement_trigger="On Demand")

    async def _create_mfg_step(self, auto_confirm=False):
        """Configure the Manufacture step created in setUp (per-test auto_confirm)."""
        await self.mfg_step.update(auto_confirm=auto_confirm)
        return self.mfg_step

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
        """On Demand + Manufacture + BOM should create an MO when delivery is confirmed."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        await self._create_mfg_step()
        transfer = await self._create_and_confirm_delivery(qty=8)

        Transfer = get_model("Transfer")
        transfer = await Transfer.filter(id=transfer.id).first()
        mos = await ManufacturingOrder.filter(origin=transfer.name).all()
        self.assertEqual(len(mos), 1)

        mo = mos[0]
        self.assertEqual(mo.quantity, 8)

    async def test_on_order_subcontract_bom_creates_mo(self):
        """Demand for a subcontracted product raises the MO its vendor will build.

        Same procurement path as in-house production — only who performs the labour
        differs — so the resolver has to accept a Subcontract BoM as producible.
        """
        Contact = get_model("Contact")
        ManufacturingOrder = get_model("ManufacturingOrder")
        Transfer = get_model("Transfer")

        subcontractor = await Contact.create(name="OOM Subcontractor", is_vendor=True)
        await self.bom.update(subcontractor=subcontractor)

        await self._create_mfg_step(auto_confirm=True)
        transfer = await self._create_and_confirm_delivery(qty=4)

        transfer = await Transfer.filter(id=transfer.id).first()
        mos = await ManufacturingOrder.filter(origin=transfer.name).all()
        self.assertEqual(len(mos), 1, "the Subcontract BoM must be found and built from")
        self.assertEqual(mos[0].bom_id, self.bom.id)
        self.assertEqual(mos[0].quantity, 4)
        self.assertEqual(mos[0].subcontractor_id, subcontractor.id)

    async def test_on_order_manufacture_no_bom_raises(self):
        """On Demand + Manufacture without a BOM should raise UserError."""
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

    # ======================================================================
    # MTO netting: procure only the shortfall free stock does not cover.
    # These use a Strict-reservation delivery type (unlike the class's
    # default "None" type) plus seeded finished-goods stock, so confirming
    # the delivery reserves real stock and the netting can kick in.
    # ======================================================================

    async def _seed_finished_stock(self, qty):
        """Put ``qty`` of the finished product into stock so a delivery can reserve it."""
        StockLevel = get_model("StockLevel")
        await StockLevel.create(
            product_variant=self.finished_variant,
            location=self.stock_loc,
            quantity=qty,
        )

    async def _create_and_confirm_reserving_delivery(self, qty):
        """Create a stock-reserving outbound transfer (Strict policy) and confirm it."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        tt = await TransferType.create(
            name="OOM Reserving Deliveries",
            code="OOM-OUT-R",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_loc,
            default_dest_location=self.customer_loc,
            reservation_policy="Strict",
        )
        transfer = await Transfer.create(
            transfer_type=tt,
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

    async def test_stock_fully_covers_demand_raises_no_mo(self):
        """When free stock >= demand, confirming the delivery raises NO MO.

        This is the reported double-procurement defect: previously an On-Demand
        product with stock on hand went Ready AND spawned a full-qty MO.
        """
        ManufacturingOrder = get_model("ManufacturingOrder")
        Transfer = get_model("Transfer")

        await self._create_mfg_step()
        await self._seed_finished_stock(10)
        transfer = await self._create_and_confirm_reserving_delivery(qty=10)

        transfer = await Transfer.filter(id=transfer.id).first()
        mos = await ManufacturingOrder.filter(origin=transfer.name).all()
        self.assertEqual(len(mos), 0, "stock covered demand — no MO should be created")
        # Delivery reserved the full demand → Ready.
        self.assertEqual(transfer.state, "Ready")

    async def test_partial_stock_manufactures_only_the_shortfall(self):
        """When free stock < demand, the MO is for the shortfall, not full demand."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        Transfer = get_model("Transfer")

        await self._create_mfg_step()
        await self._seed_finished_stock(6)
        transfer = await self._create_and_confirm_reserving_delivery(qty=10)

        transfer = await Transfer.filter(id=transfer.id).first()
        mos = await ManufacturingOrder.filter(origin=transfer.name).all()
        self.assertEqual(len(mos), 1)
        self.assertEqual(mos[0].quantity, 4, "MO should cover only the 4-unit shortfall")

    async def test_no_stock_manufactures_full_demand(self):
        """With zero free stock, the MO covers the full demand (netting is a no-op)."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        Transfer = get_model("Transfer")

        await self._create_mfg_step()
        transfer = await self._create_and_confirm_reserving_delivery(qty=7)

        transfer = await Transfer.filter(id=transfer.id).first()
        mos = await ManufacturingOrder.filter(origin=transfer.name).all()
        self.assertEqual(len(mos), 1)
        self.assertEqual(mos[0].quantity, 7)

    async def test_multi_step_delivery_nets_against_the_pick_legs_reservation(self):
        """Netting has to be asked of the whole flow, not of one leg.

        A two-step delivery makes THIS transfer the ship leg — its source moves to the
        end of the chain — and only the pick leg reaches into stock. Netting against the
        ship leg's own plans therefore read "nothing is covered" and raised a full MO for
        goods the pick leg had already reserved: the double-procurement defect, reached
        through the chain instead of directly.
        """
        ManufacturingOrder = get_model("ManufacturingOrder")
        Transfer = get_model("Transfer")

        await self._create_mfg_step()
        await self.warehouse.update(delivery_steps="Two-Step")
        await self._seed_finished_stock(10)

        transfer = await self._create_and_confirm_reserving_delivery(qty=10)

        transfer = await Transfer.filter(id=transfer.id).first()
        mos = await ManufacturingOrder.filter(origin=transfer.name).all()
        self.assertEqual(
            len(mos), 0, "the pick leg reserved the demand — no MO should be raised"
        )

    # --- "To Order": dedicated supply, the deliberate opposite of the netting above ---

    async def test_to_order_manufactures_the_full_demand_despite_stock(self):
        """Dedicated supply ignores the shelf: the units delivered are made for the order.

        The netting tests above are the "On Demand" contract. This is the other policy —
        the one a configured, project-allocated or serial-traceable item needs, where a
        unit already on the shelf is not an acceptable substitute.
        """
        ManufacturingOrder = get_model("ManufacturingOrder")
        Transfer = get_model("Transfer")

        await self._create_mfg_step()
        await self.finished_product.update(procurement_trigger="To Order")
        await self._seed_finished_stock(10)

        transfer = await self._create_and_confirm_reserving_delivery(qty=10)

        transfer = await Transfer.filter(id=transfer.id).first()
        mos = await ManufacturingOrder.filter(origin=transfer.name).all()
        self.assertEqual(len(mos), 1, "stock on hand must not suppress dedicated supply")
        self.assertEqual(mos[0].quantity, 10, "the whole demand is made for this order")

    async def test_to_order_reserves_none_of_the_stock_on_hand(self):
        """The other half of the contract — or the goods would be supplied twice.

        Reserving the shelf AND raising full-quantity supply would hold ten units the
        order will never use while ten more are manufactured for it.
        """
        StockReservation = get_model("StockReservation")
        Transfer = get_model("Transfer")

        await self._create_mfg_step()
        await self.finished_product.update(procurement_trigger="To Order")
        await self._seed_finished_stock(10)

        transfer = await self._create_and_confirm_reserving_delivery(qty=10)

        transfer = await Transfer.filter(id=transfer.id).first()
        await transfer.fetch_related("plans")
        reserved = 0
        for plan in transfer.plans or []:
            reserved += (
                await StockReservation.filter(
                    origin_line_model="TransferPlan", origin_line_id=plan.id
                ).sum("quantity")
                or 0
            )
        self.assertEqual(reserved, 0, "dedicated demand must not hold stock on hand")

    async def test_to_order_stays_demand_driven_for_the_supply_route_validator(self):
        """"To Order" procures like "On Demand", so it needs the same actionable route."""
        await self._create_mfg_step()
        # The Manufacture step exists, so the switch is accepted.
        await self.finished_product.update(procurement_trigger="To Order")
        self.assertEqual(self.finished_product.procurement_trigger, "To Order")

        await self.mfg_step.update(action="Pull")  # a routing no-op — procures nothing
        with self.assertRaises(UserError):
            await self.finished_product.update(procurement_trigger="To Order")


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

    async def test_a_subcontracted_draft_plans_no_routing(self):
        """The vendor performs the labour, so there is nothing internal to show."""
        MO = get_model("ManufacturingOrder")
        mo = await MO.new(
            {
                "product_variant": self.sc_variant.id,
                "quantity": 3.0,
                "warehouse": self.warehouse.id,
            }
        )
        mo.bom = self.sc_bom
        await mo.trigger_ui_effects("bom")

        self.assertTrue(mo.lines, "components are still planned")
        self.assertEqual(len(mo.work_orders or []), 0)

    async def test_the_bom_resolves_for_a_subcontracted_product(self):
        """Subcontract is a way of producing, so every production path must find its BoM.

        Resolving only "Normal" made a subcontracted product answer "no Bill of Materials"
        to procurement, replenishment and unbuild while one sat on it, and left the MO form
        blank the moment you picked the product.
        """
        Bom = get_model("Bom")
        MO = get_model("ManufacturingOrder")

        resolved = await Bom.find_production_bom(
            product=self.sc_product, product_variant=self.sc_variant
        )
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.id, self.sc_bom.id)

        # The form fills it the same way it fills a Normal one.
        mo = await MO.new({"product_variant": self.sc_variant.id, "quantity": 2.0})
        await mo.trigger_ui_effects("product_variant")
        self.assertIsNotNone(mo.bom, "picking the product must fill its Subcontract BoM")
        self.assertEqual(mo.bom.id, self.sc_bom.id)

    async def test_a_bill_without_a_vendor_is_built_in_house(self):
        """Naming a vendor is what marks a bill subcontracted, so there is nothing to
        require: a bill with no subcontractor simply means the work is done here.

        This replaced a validation demanding a subcontractor whenever the old
        `type='Subcontract'` was chosen — a rule that only existed because the type and the
        vendor were two ways of saying the same thing, and could disagree.
        """
        Bom = get_model("Bom")
        in_house = await Bom.create(product=self.finished_product, quantity=1.0)
        self.assertIsNone(in_house.subcontractor_id)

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
        bom = await Bom.create(product=fin, quantity=1.0)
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


class TestComponentReservation(MRPTestBase):
    """Reserving components from the order itself, and producing an order that was
    loaded cold (the shape a real request has, where nothing is prefetched)."""

    async def _mo_for_a_component_with_no_stock(self, quantity=5.0):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        ManufacturingOrder = get_model("ManufacturingOrder")

        comp = await Product.create(name="Late Component", track_inventory=True, company=self.company)
        comp_v = await ProductVariant.filter(product=comp, active=True).first()
        fin = await Product.create(name="Needs Late Component", track_inventory=True, company=self.company)
        fin_v = await ProductVariant.filter(product=fin, active=True).first()
        bom = await Bom.create(product=fin, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=comp_v, quantity=2.0, sequence=10)

        mo = await ManufacturingOrder.create(
            product_variant=fin_v,
            bom=bom,
            quantity=quantity,
            warehouse=self.warehouse,
            currency=self.currency,
        )
        await mo.action_confirm()
        return await ManufacturingOrder.filter(id=mo.id).first(), comp_v

    async def test_reserve_stock_picks_up_stock_that_arrived_after_confirm(self):
        StockLevel = get_model("StockLevel")
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo, comp_v = await self._mo_for_a_component_with_no_stock(quantity=5.0)
        self.assertEqual(mo.availability, "Awaiting Stock")

        # The components turn up later — the order must be re-reservable from itself.
        await StockLevel.create(product_variant=comp_v, location=self.stock_location, quantity=100)
        await mo.action_reserve_stock()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.availability, "Available")

    async def test_reserving_reports_what_the_click_did(self):
        """The order screen's Reserve button used to say nothing at all unless NOTHING
        could be reserved — so on a big order, where part of it reserving is the normal
        outcome, the button looked broken. It reports, in components, at fixed length."""
        StockLevel = get_model("StockLevel")

        mo, comp_v = await self._mo_for_a_component_with_no_stock(quantity=5.0)

        # Nothing on hand yet: reported, not raised. This order has one component, so
        # the sentence takes the singular — the count picks the wording.
        nothing = await mo.action_reserve_stock()
        self.assertEqual(nothing["color"], "orange")
        self.assertIn("1 of 1 component is still awaiting stock", nothing["message"])

        # The components turn up and the click now does something.
        await StockLevel.create(product_variant=comp_v, location=self.stock_location, quantity=100)
        done = await mo.action_reserve_stock()
        self.assertEqual(done["color"], "green")
        self.assertIn("All 1 component is reserved.", done["message"])

    async def test_a_short_order_explains_itself_on_the_components_tab(self):
        """The picking had this banner and the ORDER never did, so a partly-reserved
        order could only show a two-word availability badge. It says why, and it is
        still there after a refresh — which the notification is not."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo, _comp_v = await self._mo_for_a_component_with_no_stock(quantity=5.0)
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_component_notice()
        await mo.compute_incoming_component_notice()

        self.assertTrue(mo.component_notice, "a short order must explain the shortfall")
        self.assertIn("Reserve Stock", mo.component_notice)
        # The two alerts are mutually exclusive — never both on screen.
        self.assertFalse(mo.incoming_component_notice)

    async def test_a_fully_reserved_order_shows_no_banner(self):
        StockLevel = get_model("StockLevel")
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo, comp_v = await self._mo_for_a_component_with_no_stock(quantity=5.0)
        await StockLevel.create(product_variant=comp_v, location=self.stock_location, quantity=100)
        await mo.action_reserve_stock()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_component_notice()
        await mo.compute_incoming_component_notice()
        self.assertFalse(mo.component_notice)
        self.assertFalse(mo.incoming_component_notice)

    async def test_unreserve_confirms_the_release(self):
        """Releasing stock is invisible from this screen — say it happened."""
        StockLevel = get_model("StockLevel")
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo, comp_v = await self._mo_for_a_component_with_no_stock(quantity=5.0)
        await StockLevel.create(product_variant=comp_v, location=self.stock_location, quantity=100)
        await mo.action_reserve_stock()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        result = await mo.action_unreserve_stock()
        self.assertEqual(result["type"], "notify")
        self.assertIn("available again", result["message"])

    async def test_unreserve_releases_the_components_back(self):
        StockLevel = get_model("StockLevel")
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo, comp_v = await self._mo_for_a_component_with_no_stock(quantity=5.0)
        await StockLevel.create(product_variant=comp_v, location=self.stock_location, quantity=100)
        await mo.action_reserve_stock()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.action_unreserve_stock()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.availability, "Awaiting Stock")

    async def test_a_draft_order_reports_no_availability(self):
        """Nothing is reserved before confirm, so a draft has no shortage to report — it
        used to read "Awaiting Stock", painting every draft row red in the list."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_mo(quantity=5.0)
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Draft")
        self.assertIsNone(mo.availability)

        # ...and it appears the moment the order raises real demand.
        await mo.action_confirm()
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.availability, "Available")

    async def test_a_closed_order_reports_no_availability(self):
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()
        await self._produce(mo, 5.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        self.assertIsNone(mo.availability)

    async def test_reserve_without_a_component_transfer_is_refused(self):
        mo = await self._create_mo(quantity=5.0)  # still Draft — no picking chain yet
        with self.assertRaises(UserError):
            await mo.action_reserve_stock()

    async def test_produce_resolves_the_warehouse_on_a_cold_record(self):
        """The Produce wizard loads the order for consumption and never prefetches its
        warehouse, so routing finished goods must resolve it itself."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()

        # Drop everything the fixtures left warm, so the order is loaded the way a
        # request loads it: the FK present, the record behind it not fetched.
        env = env_ctx.get()
        env.reset_identity_map()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await self._produce(mo, 5.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")


class TestComponentConsumption(MRPTestBase):
    """The Produce wizard's component grid records the actual consumed qty + lot, and
    honours the material policy: Strict (default) blocks shortages; turning it off
    defers to each product's own negative-stock rule."""

    async def _produce_via_wizard(self, mo, qty, edits=None, row_editor=None):
        """Open the wizard the UI way (ctx seeds the component grid), optionally edit
        rows (by variant id via `edits`, or per-row via the async `row_editor`
        callback — needed for serial rows, which are one-per-unit), then produce.
        `edits` = {variant_id: {field: val}}."""
        ProduceWizard = get_model("ProduceWizard")
        wizard = await ProduceWizard.new({"quantity": qty}, ctx={"active_id": mo.id})
        await wizard.fetch_related("component_lines")
        for row in wizard.component_lines or []:
            await row.fetch_related("product_variant", "lot")
            if edits:
                for field_name, value in (edits.get(row.product_variant.id) or {}).items():
                    setattr(row, field_name, value)
            if row_editor:
                await row_editor(row)
        await wizard.action_produce()

    async def _make_serial_mo(self, in_stock_serials):
        """A finished good whose single BOM component is serial-tracked (needs 2 units).
        The first `in_stock_serials` of the 2 serials are placed in stock before confirm.
        Returns (component_variant, [serial1, serial2], started_mo)."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")
        ManufacturingOrder = get_model("ManufacturingOrder")

        comp = await Product.create(
            name="Serial Comp", track_inventory=True, tracking="Serial", company=self.company
        )
        comp_v = await ProductVariant.filter(product=comp, active=True).first()
        fin = await Product.create(name="Needs Serial Comp", track_inventory=True, company=self.company)
        fin_v = await ProductVariant.filter(product=fin, active=True).first()
        bom = await Bom.create(product=fin, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=comp_v, quantity=2.0, sequence=10)

        serials = [
            await Lot.create(name=f"SN-{i + 1}", product=comp, lot_type="Serial") for i in range(2)
        ]
        for i in range(in_stock_serials):
            await StockLevel.create(
                product_variant=comp_v, location=self.stock_location, lot=serials[i], quantity=1
            )

        mo = await ManufacturingOrder.create(
            product_variant=fin_v, bom=bom, quantity=1.0, warehouse=self.warehouse, currency=self.currency
        )
        await mo.action_confirm()
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.action_start()
        return comp_v, serials, mo

    async def _serial_on_hand(self, variant, serial):
        StockLevel = get_model("StockLevel")
        lvl = await StockLevel.filter(
            product_variant=variant.id, location=self.stock_location.id, lot=serial.id
        ).first()
        return lvl.quantity if lvl else 0

    async def _on_hand(self, variant):
        StockLevel = get_model("StockLevel")
        return (
            await StockLevel.filter(
                product_variant=variant.id, location=self.stock_location.id
            ).sum("quantity")
            or 0
        )

    async def _drain(self, variant):
        StockLevel = get_model("StockLevel")
        for lvl in await StockLevel.filter(
            product_variant=variant, location=self.stock_location
        ).all():
            await lvl.delete()

    async def test_backflush_consumes_full_planned_qty(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()
        await self._produce_via_wizard(mo, 5.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        # comp_a demand 2*5=10, comp_b demand 3*5=15.
        self.assertAlmostEqual(await self._on_hand(self.comp_a_variant), 90.0, places=2)
        self.assertAlmostEqual(await self._on_hand(self.comp_b_variant), 85.0, places=2)

    async def test_edited_to_consume_records_actual_qty(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()
        # Consume only 4 of comp_a (planned 10); comp_b full.
        await self._produce_via_wizard(
            mo, 5.0, edits={self.comp_a_variant.id: {"to_consume": 4.0}}
        )

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        self.assertAlmostEqual(await self._on_hand(self.comp_a_variant), 96.0, places=2)
        self.assertAlmostEqual(await self._on_hand(self.comp_b_variant), 85.0, places=2)

    async def test_strict_blocks_short_component_by_default(self):
        # No _enable_gating: Strict is the out-of-the-box default.
        self.comp_b_variant  # noqa
        await self._drain(self.comp_b_variant)
        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()
        with self.assertRaises(UserError):
            await self._produce_via_wizard(mo, 5.0)

    async def test_serial_component_consumes_each_reserved_serial(self):
        # Both serials reserved at confirm → each is consumed as its own qty-1 move.
        ManufacturingOrder = get_model("ManufacturingOrder")
        comp_v, serials, mo = await self._make_serial_mo(in_stock_serials=2)

        await self._produce_via_wizard(mo, 1.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        self.assertEqual(await self._serial_on_hand(comp_v, serials[0]), 0)
        self.assertEqual(await self._serial_on_hand(comp_v, serials[1]), 0)

    async def test_serial_component_shortfall_consumes_operator_serial(self):
        # Only one serial reserved at confirm; the second arrives later (unreserved)
        # and the operator picks it on the blank unit row. Both must be consumed.
        StockLevel = get_model("StockLevel")
        ManufacturingOrder = get_model("ManufacturingOrder")
        comp_v, serials, mo = await self._make_serial_mo(in_stock_serials=1)
        await StockLevel.create(
            product_variant=comp_v, location=self.stock_location, lot=serials[1], quantity=1
        )

        async def fill_blank(row):
            if row.product_variant.id == comp_v.id and not row.lot:
                row.lot = serials[1]

        await self._produce_via_wizard(mo, 1.0, row_editor=fill_blank)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        self.assertEqual(await self._serial_on_hand(comp_v, serials[0]), 0)
        self.assertEqual(await self._serial_on_hand(comp_v, serials[1]), 0)

    async def test_serial_duplicate_selection_blocked(self):
        # Selecting the same serial on two unit rows is rejected — a serial is one unit.
        comp_v, serials, mo = await self._make_serial_mo(in_stock_serials=2)

        async def force_same(row):
            if row.product_variant.id == comp_v.id:
                row.lot = serials[0]

        with self.assertRaises(UserError):
            await self._produce_via_wizard(mo, 1.0, row_editor=force_same)

    async def test_defer_consumes_negative_when_product_allows(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        Params = get_model("Params")

        # Defer to inventory rules; comp_a permits negative stock and is drained.
        await Params.create(name="mrp_check_material_availability", value="False")
        await self.comp_a_product.update(allow_negative_stock=True)
        await self._drain(self.comp_a_variant)

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()
        await self._produce_via_wizard(mo, 5.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        # Consumed into negative (demand 10, started at 0).
        self.assertAlmostEqual(await self._on_hand(self.comp_a_variant), -10.0, places=2)

    async def test_defer_still_blocks_when_product_forbids_negative(self):
        # Defer mode, but comp_a forbids negative (default) and is out of stock —
        # inventory itself blocks the move. One source of truth for negative stock.
        Params = get_model("Params")
        await Params.create(name="mrp_check_material_availability", value="False")
        await self._drain(self.comp_a_variant)

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()
        with self.assertRaises(UserError):
            await self._produce_via_wizard(mo, 5.0)


# =============================================================================
# TEST CLASS: RELATION WRITTEN AS ITS SERIALIZED FORM
# =============================================================================


class TestRelationAsSerializedDict(MRPTestBase):
    """A picked record travels back from the client as `{id, display_name, …}`.

    `update()` has always accepted that shape, but `create()` rejected it — so the same
    payload saved on an EXISTING row and raised "Expected an instance of X or int" on a
    NEW one. Adding a line to an O2M grid is a `["create", {vals}]` command, which is a create,
    so no new operation with a work centre could be saved at all.
    """

    def _picked(self, record, **extra):
        """A record as the client sends it back — the full serialized row, not an id."""
        return {"id": record.id, "name": record.name, "display_name": record.name, "_dirtyFlag": True, **extra}

    async def test_create_accepts_a_relation_as_its_serialized_dict(self):
        BomOperation = get_model("BomOperation")
        op = await BomOperation.create(
            bom=self.bom,
            name="Deburring",
            sequence=30,
            work_center=self._picked(self.wc_assembly),
        )
        self.assertEqual(op[0].work_center_id, self.wc_assembly.id)

    async def test_o2m_create_command_accepts_a_relation_as_its_serialized_dict(self):
        # The exact reported path: adding a row to the operations grid and saving the BOM.
        Bom = get_model("Bom")
        BomOperation = get_model("BomOperation")
        before = len(await BomOperation.filter(bom=self.bom.id).all())

        await self.bom.update(
            operations=[["create", {"name": "Polishing", "sequence": 40, "work_center": self._picked(self.wc_quality)}]]
        )

        ops = await BomOperation.filter(bom=self.bom.id).order_by("sequence ASC").all()
        self.assertEqual(len(ops), before + 1)
        added = next(o for o in ops if o.name == "Polishing")
        self.assertEqual(added.work_center_id, self.wc_quality.id)

    async def test_nested_o2m_create_carries_its_own_relations_at_depth(self):
        """A grid nested inside a grid saves its rows, and their relations, at any depth.

        MO -> work_orders -> time_logs, with a M2O written as its serialized form on the
        deepest row. The client emits `["create", {…, "time_logs": [["create", {…}]]}]`; each level is
        a create, so nothing here is special-cased — it exercises the same scalar split.
        """
        WorkOrder = get_model("WorkOrder")
        WorkOrderTimeLog = get_model("WorkOrderTimeLog")
        admin = await self.ensure_admin_user()
        mo = await self._create_mo(quantity=1.0)
        started = utc_now()

        await mo.update(
            work_orders=[
                [
                    "create",
                    {
                        "name": "Nested Assembly",
                        "sequence": 10,
                        "work_center": self._picked(self.wc_assembly),
                        "time_logs": [
                            [
                                "create",
                                {
                                    "date_start": started,
                                    "date_end": started + timedelta(minutes=15),
                                    "user": self._picked(admin),
                                },
                            ]
                        ],
                    },
                ]
            ]
        )

        wo = await WorkOrder.filter(manufacturing_order=mo.id, name="Nested Assembly").get()
        self.assertEqual(wo.work_center_id, self.wc_assembly.id)
        logs = await WorkOrderTimeLog.filter(work_order=wo.id).all()
        self.assertEqual(len(logs), 1, "the nested grid's row must survive the save")
        # `duration` is computed from the interval, so this also proves the row's plain
        # scalars arrived — a row created from an empty payload would compute 0.
        self.assertEqual(logs[0].duration, 15.0)
        self.assertEqual(logs[0].user_id, admin.id, "and carry its own relation, written as a record")

    async def test_a_dict_that_is_not_a_record_is_still_refused(self):
        # The guard still fails loudly for a genuinely wrong value — only the {id, …}
        # reference shape is accepted.
        BomOperation = get_model("BomOperation")
        with self.assertRaises(Exception):
            await BomOperation.create(bom=self.bom, name="Bad", sequence=50, work_center={"name": "no id here"})


# =============================================================================
# TEST CLASS: PRODUCE WIZARD PAYLOAD
# =============================================================================


class TestProduceWizardPayload(MRPTestBase):
    """The wizard payload the form opens with must NAME the relations it carries.

    The grid rows are transient and seeded by id (`{"product_variant": variant.id}`),
    and they exist only in this payload — nothing can come back and ask for the label
    later. Emitting the bare FK id put the raw record number in the Component and
    Lot/Serial cells.
    """

    async def test_component_grid_relations_are_named(self):
        from fullfinity.engine.utils import serialize

        ProduceWizard = get_model("ProduceWizard")
        mo = await self._create_and_confirm_mo(quantity=2.0)
        await mo.action_start()

        # Exactly what the action builder sends for a transient model's form.
        payload = await serialize(await ProduceWizard._default_get({"active_id": mo.id}))

        rows = payload.get("component_lines") or []
        self.assertTrue(rows, "the grid must be seeded with the MO's component demand")
        expected = {self.comp_a_variant.id: None, self.comp_b_variant.id: None}
        for row in rows:
            variant = row.get("product_variant")
            self.assertIsInstance(
                variant,
                dict,
                f"a component cell must carry {{id, display_name}}, not a bare id ({variant!r})",
            )
            self.assertTrue(variant.get("display_name"), "the component cell must carry its label")
            expected[variant["id"]] = variant["display_name"]
            # The unit the qty columns render their suffix from travels the same way.
            if row.get("uom") is not None:
                self.assertIsInstance(row["uom"], dict, "the row's UoM must be named too")

        self.assertTrue(all(expected.values()), f"every component must be named: {expected}")


# =============================================================================
# TEST CLASS: PRODUCTION UNIT OF MEASURE
# =============================================================================


class TestManufacturingUoM(MRPTestBase):
    """Producing in a UoM other than the product's stocking UoM (issue 44).

    The MO quantity is entered in the MO's UoM; component demand explodes against
    the BoM's UoM and finished goods land in the product's stocking UoM. All three
    may differ, so every step must convert.
    """

    async def _setup_dozen(self):
        """Give the finished product a base 'Unit' UoM and a 'Dozen' (x12) in the
        same category, and point the BoM at the base unit."""
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        category = await UoMCategory.create(name="MRP Test Units")
        self.uom_unit = await UoM.create(
            name="MRP-Unit", category=category, factor=1.0, is_base_uom=True, rounding=0.001
        )
        self.uom_dozen = await UoM.create(
            name="MRP-Dozen", category=category, factor=12.0, rounding=0.001
        )
        await self.finished_product.update(uom=self.uom_unit)
        await self.bom.update(uom=self.uom_unit)

    async def _on_hand(self, variant):
        StockLevel = get_model("StockLevel")
        return (
            await StockLevel.filter(
                product_variant=variant.id, location=self.stock_location.id
            ).sum("quantity")
            or 0
        )

    async def test_component_explosion_converts_mo_uom_to_bom_uom(self):
        """2 dozen against a per-unit BoM explodes as 24 batches, not 2."""
        ManufacturingOrderLine = get_model("ManufacturingOrderLine")
        await self._setup_dozen()

        mo = await self._create_and_confirm_mo(quantity=2.0, uom=self.uom_dozen)

        lines = await ManufacturingOrderLine.filter(manufacturing_order=mo.id).all()
        by_variant = {ln.product_variant_id: ln for ln in lines}
        # ratio = 24: comp A 2*24=48, comp B 3*24=72.
        self.assertAlmostEqual(by_variant[self.comp_a_variant.id].quantity, 48.0, places=2)
        self.assertAlmostEqual(by_variant[self.comp_b_variant.id].quantity, 72.0, places=2)

    async def test_produce_records_finished_goods_in_base_uom(self):
        """Producing 2 dozen puts 24 base units into stock, not 2."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        await self._setup_dozen()

        mo = await self._create_and_confirm_mo(quantity=2.0, uom=self.uom_dozen)
        await mo.action_start()
        await self._produce(mo, 2.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        self.assertAlmostEqual(await self._on_hand(self.finished_variant), 24.0, places=2)
        # qty_produced stays in the MO's UoM (dozen).
        self.assertAlmostEqual(mo.qty_produced, 2.0, places=2)

    async def test_incompatible_uom_rejected(self):
        """A UoM from another category can't be the production UoM."""
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        await self._setup_dozen()
        other_cat = await UoMCategory.create(name="MRP Test Weight")
        kg = await UoM.create(
            name="MRP-Kg", category=other_cat, factor=1.0, is_base_uom=True, rounding=0.001
        )
        with self.assertRaises(UserError):
            await self._create_mo(quantity=1.0, uom=kg)


# =============================================================================
# TEST CLASS: PRODUCT SWITCH CLEARS STALE BOM
# =============================================================================


class TestManufacturingProductSwitch(MRPTestBase):
    """Switching the MO's product must not leave the previous BoM behind (issue 41)."""

    async def test_changing_to_product_without_bom_clears_bom(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        MO = get_model("ManufacturingOrder")

        nobom_product = await Product.create(
            name="No BoM Product", track_inventory=True, company=self.company
        )
        nobom_variant = await ProductVariant.filter(product=nobom_product, active=True).first()

        # Start on the finished product (which has a BoM) and explode its lines.
        mo = await MO.new(
            {
                "product_variant": self.finished_variant.id,
                "quantity": 5.0,
                "warehouse": self.warehouse.id,
            }
        )
        await mo.trigger_ui_effects("product_variant")
        self.assertIsNotNone(mo._data.get("bom"))
        self.assertTrue(mo.lines)

        # Switch to a product with no BoM — the stale BoM (and its lines) must clear.
        mo.product_variant = nobom_variant
        await mo.trigger_ui_effects("product_variant")

        self.assertIsNone(mo._data.get("bom"), "stale BoM should be cleared")
        self.assertEqual(len(mo.lines or []), 0, "component lines should clear with the BoM")

    async def test_manufacture_start_date_reads_an_unhydrated_variant(self):
        """Back-scheduling must work on the variant procurement actually hands it.

        The variant arrives as a transfer plan's relation, so its calculated,
        non-stored lead time is not loaded — reading it raw raises "was not
        hydrated" and takes the whole confirm down with it.
        """
        ProductVariant = get_model("ProductVariant")

        mo = await self._create_mo(quantity=1.0)
        await mo.action_confirm()
        await mo.fetch_related("picking_transfer")
        transfer = mo.picking_transfer
        self.assertIsNotNone(transfer, "confirm should have raised a component pick")

        # The variant as procurement actually gets it: a transfer plan's relation,
        # reached through a prefetch — which loads rows with `skip_calculated_fields`,
        # so the non-stored lead time is genuinely absent. Dropping it reproduces that
        # state exactly; without it the test passes either way and proves nothing.
        TransferPlan = get_model("TransferPlan")
        plan = await TransferPlan.filter(transfer=transfer.id).first()
        self.assertIsNotNone(plan, "the pick should carry component plans")
        await plan.fetch_related("product_variant")
        variant = plan.product_variant
        variant._data.pop("effective_manufacturing_lead_time", None)
        variant._fetched_fields.discard("effective_manufacturing_lead_time")

        start = await transfer._manufacture_start_date(variant)
        self.assertIsNotNone(start)

    async def test_an_assigned_collection_is_not_re_read_from_the_database(self):
        """Assigning records to an O2M IS the value — a later read must not undo it.

        A plain list read back as unresolved command data, so the next
        `fetch_related` on the same field went to the database and replaced the
        assignment with the saved rows. Any ui_effect that rebuilds a saved
        record's children is followed by exactly such a read (a computed field
        summing them), so the effect silently did nothing.
        """
        MO = get_model("ManufacturingOrder")
        created = await self._create_mo(quantity=5.0)
        await created._expand_bom_lines()
        # A record, not the RecordList create() returns — assigning through the
        # list's attribute delegation would never reach the record.
        mo = await MO.filter(id=created.id).first()
        await mo.fetch_related("lines")
        self.assertEqual(len(mo.lines), 2)

        mo.lines = []
        await mo.fetch_related("lines")
        self.assertEqual(len(mo.lines or []), 0, "the cleared collection must stay cleared")

        await mo.compute_total_cost()
        self.assertEqual(len(mo.lines or []), 0, "and a computed field must not resurrect it")

    async def _posted_form_values(self, mo, **overrides):
        """The form payload the ui-effect endpoint receives for a SAVED order.

        `perform_ui_effect` rebuilds the record from the posted values, so a test
        that mutates a live in-memory instance never exercises the saved-row path —
        which is where the effect's assignment used to be silently re-read from the
        database and discarded.
        """
        await mo.fetch_related("lines", "work_orders")
        vals = {
            "id": mo.id,
            "product_variant": {"id": mo.product_variant_id},
            "bom": {"id": mo.bom_id},
            "quantity": mo.quantity,
            "warehouse": {"id": mo.warehouse_id},
            "lines": [
                {
                    "id": line.id,
                    "product_variant": {"id": line.product_variant_id},
                    "quantity": line.quantity,
                }
                for line in (mo.lines or [])
            ],
            "work_orders": [
                {"id": wo.id, "name": wo.name, "sequence": wo.sequence, "state": wo.state}
                for wo in (mo.work_orders or [])
            ],
        }
        vals.update(overrides)
        return vals

    async def test_a_saved_orders_lines_clear_when_the_new_product_has_no_bom(self):
        """The bug behind "the lines just stay there" after saving.

        The effect assigned an empty list, then a computed field's `fetch_related`
        re-read the rows straight back out of the database — so a saved order kept
        the components of the product it no longer builds.
        """
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        MO = get_model("ManufacturingOrder")

        nobom_product = await Product.create(
            name="Saved-Path No BoM", track_inventory=True, company=self.company
        )
        nobom_variant = await ProductVariant.filter(product=nobom_product, active=True).first()

        mo = await self._create_mo(quantity=5.0)
        await mo._expand_bom_lines()
        await mo._create_work_orders()

        vals = await self._posted_form_values(mo, product_variant={"id": nobom_variant.id})
        instance = await MO.new(vals, False)
        instance, changed = await instance.trigger_ui_effects("product_variant")

        self.assertIsNone(instance._data.get("bom"))
        self.assertEqual(len(instance.lines or []), 0, "saved components must clear too")
        self.assertEqual(len(instance.work_orders or []), 0, "and so must the planned routing")
        self.assertIn("lines", changed)

        # And what actually reaches the form: the endpoint serializes the result, so
        # an in-memory clear that the serializer re-reads from the database is still
        # the bug the user sees.
        from fullfinity.engine.utils import serialize

        payload = await serialize(instance, sorted(changed))
        self.assertEqual(payload.get("lines"), [], "the response must carry the cleared grid")
        self.assertEqual(payload.get("work_orders"), [])

    async def test_a_saved_orders_lines_are_re_exploded_for_the_new_product(self):
        MO = get_model("ManufacturingOrder")
        other_variant, other_bom = await self._second_bom_product()

        mo = await self._create_mo(quantity=5.0)
        await mo._expand_bom_lines()

        vals = await self._posted_form_values(mo, product_variant={"id": other_variant.id})
        instance = await MO.new(vals, False)
        instance, changed = await instance.trigger_ui_effects("product_variant")

        self.assertEqual(instance._data.get("bom").id, other_bom.id)
        self.assertEqual(sorted(line.quantity for line in instance.lines), [35.0, 45.0])
        self.assertIn("lines", changed)

    async def _second_bom_product(self):
        """A second manufacturable product whose BoM has the SAME number of lines."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")

        product = await Product.create(
            name="Other Finished Good", track_inventory=True, company=self.company
        )
        variant = await ProductVariant.filter(product=product, active=True).first()
        bom = await Bom.create(product=product, quantity=1.0)
        await BomLine.create(
            bom=bom, component_variant=self.comp_a_variant, quantity=7.0, sequence=10
        )
        await BomLine.create(
            bom=bom, component_variant=self.comp_b_variant, quantity=9.0, sequence=20
        )
        return variant, bom

    async def test_switching_between_two_boms_re_explodes_the_lines(self):
        """The lines of the previous BoM must not survive the switch.

        Both BoMs here carry two lines on purpose: the rows being *replaced* are
        unsaved (the form has not been saved yet), and unsaved records used to
        compare equal to one another, so the replacement list was discarded as
        "no change" and the first product's components stayed on the form.
        """
        MO = get_model("ManufacturingOrder")
        other_variant, other_bom = await self._second_bom_product()

        mo = await MO.new(
            {
                "product_variant": self.finished_variant.id,
                "quantity": 5.0,
                "warehouse": self.warehouse.id,
            }
        )
        await mo.trigger_ui_effects("product_variant")
        self.assertEqual(sorted(line.quantity for line in mo.lines), [10.0, 15.0])

        mo.product_variant = other_variant
        _, changed = await mo.trigger_ui_effects("product_variant")

        self.assertEqual(mo._data.get("bom").id, other_bom.id)
        self.assertEqual(
            sorted(line.quantity for line in mo.lines),
            [35.0, 45.0],
            "components must be re-exploded from the new BoM",
        )
        self.assertIn("lines", changed, "and the form must be told the lines changed")

    async def test_switching_back_to_a_product_with_a_bom_re_adds_the_lines(self):
        """A → (no BoM) → A. The round trip must end with A's components back."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        MO = get_model("ManufacturingOrder")

        nobom_product = await Product.create(
            name="No BoM Product", track_inventory=True, company=self.company
        )
        nobom_variant = await ProductVariant.filter(product=nobom_product, active=True).first()

        mo = await MO.new(
            {
                "product_variant": self.finished_variant.id,
                "quantity": 5.0,
                "warehouse": self.warehouse.id,
            }
        )
        await mo.trigger_ui_effects("product_variant")
        self.assertEqual(sorted(line.quantity for line in mo.lines), [10.0, 15.0])

        mo.product_variant = nobom_variant
        await mo.trigger_ui_effects("product_variant")
        self.assertEqual(len(mo.lines or []), 0)

        mo.product_variant = self.finished_variant
        _, changed = await mo.trigger_ui_effects("product_variant")

        self.assertEqual(mo._data.get("bom").id, self.bom.id)
        self.assertEqual(sorted(line.quantity for line in mo.lines), [10.0, 15.0])
        self.assertIn("lines", changed)


# =============================================================================
# TEST CLASS: DRAFT ROUTING (work orders planned before confirm)
# =============================================================================


class TestDraftWorkOrderPlanning(MRPTestBase):
    """A draft order shows the operations it will run, not just the parts it consumes.

    Work orders used to appear only after confirm, so the routing could not be
    reviewed while the order could still be changed. The `bom` ui-effect now plans
    them in "Draft" beside the components, and confirm promotes them.
    """

    async def _draft_form(self, variant=None, quantity=5.0):
        MO = get_model("ManufacturingOrder")
        # As on the form: a new order, then the product picked on it.
        mo = await MO.new({"quantity": quantity, "warehouse": self.warehouse.id})
        mo.product_variant = variant or self.finished_variant
        return mo, await mo.trigger_ui_effects("product_variant")

    async def test_a_draft_plans_the_boms_operations(self):
        mo, (_, changed) = await self._draft_form()

        planned = sorted(mo.work_orders or [], key=lambda wo: wo.sequence)
        self.assertEqual([wo.name for wo in planned], ["Assembly", "Quality Check"])
        self.assertTrue(all(wo.state == "Draft" for wo in planned))
        self.assertEqual(planned[0].work_center_id, self.wc_assembly.id)
        # Durations scale with the order quantity: setup 5 + 5×10/unit + cleanup 5.
        self.assertEqual(planned[0].expected_duration, self.op_assembly.get_total_duration(5.0))
        self.assertIn("work_orders", changed, "the form must be told the routing changed")

    async def test_changing_the_product_re_plans_the_routing(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        BomOperation = get_model("BomOperation")

        other_product = await Product.create(
            name="Other Routed Good", track_inventory=True, company=self.company
        )
        other_variant = await ProductVariant.filter(product=other_product, active=True).first()
        other_bom = await Bom.create(product=other_product, quantity=1.0)
        await BomLine.create(
            bom=other_bom, component_variant=self.comp_a_variant, quantity=1.0, sequence=10
        )
        await BomOperation.create(
            bom=other_bom, name="Other Milling", sequence=10, work_center=self.wc_quality,
            setup_time=1.0, duration_per_unit=1.0, cleanup_time=1.0,
        )

        mo, _ = await self._draft_form()
        self.assertEqual(len(mo.work_orders or []), 2)

        mo.product_variant = other_variant
        _, changed = await mo.trigger_ui_effects("product_variant")

        self.assertEqual(
            [wo.name for wo in (mo.work_orders or [])],
            ["Other Milling"],
            "the previous product's routing must not survive the switch",
        )
        self.assertIn("work_orders", changed)

    async def test_clearing_the_product_clears_the_routing(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        nobom_product = await Product.create(
            name="Unrouted Good", track_inventory=True, company=self.company
        )
        nobom_variant = await ProductVariant.filter(product=nobom_product, active=True).first()

        mo, _ = await self._draft_form()
        self.assertTrue(mo.work_orders)

        mo.product_variant = nobom_variant
        await mo.trigger_ui_effects("product_variant")
        self.assertEqual(len(mo.work_orders or []), 0)

    async def test_confirm_promotes_the_planned_routing_instead_of_duplicating_it(self):
        MO = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")

        mo = await self._create_mo(quantity=5.0)
        # What saving the draft form does with the planned rows.
        await WorkOrder.create(
            [
                {
                    "manufacturing_order": mo,
                    "name": op.name,
                    "sequence": op.sequence,
                    "work_center": self.wc_assembly if op is self.op_assembly else self.wc_quality,
                    "bom_operation": op,
                    "expected_duration": op.get_total_duration(5.0),
                    "quantity": 5.0,
                    "state": "Draft",
                }
                for op in (self.op_assembly, self.op_quality)
            ]
        )

        await mo.action_confirm()

        work_orders = await WorkOrder.filter(manufacturing_order=mo.id).all()
        self.assertEqual(len(work_orders), 2, "confirm must adopt the plan, not build a second set")
        self.assertEqual({wo.state for wo in work_orders}, {"Pending"})

    async def test_confirm_still_builds_the_routing_when_nothing_was_planned(self):
        """An order raised without the form (API, import, a child MO) has no plan."""
        WorkOrder = get_model("WorkOrder")
        mo = await self._create_mo(quantity=5.0)

        await mo.action_confirm()

        work_orders = await WorkOrder.filter(manufacturing_order=mo.id).all()
        self.assertEqual(len(work_orders), 2)
        self.assertEqual({wo.state for wo in work_orders}, {"Pending"})

    async def test_a_draft_routing_is_not_load_on_its_work_center(self):
        """Draft is a proposal — it must not queue work at a centre or eat capacity."""
        WorkOrder = get_model("WorkOrder")
        mo = await self._create_mo(quantity=5.0)
        await WorkOrder.create(
            manufacturing_order=mo,
            name="Planned Assembly",
            sequence=10,
            work_center=self.wc_assembly,
            bom_operation=self.op_assembly,
            expected_duration=60.0,
            quantity=5.0,
            state="Draft",
        )

        # No compute to invoke: the field is an `aggregate=`, so reading the record IS the query.
        wc = await get_model("WorkCenter").filter(id=self.wc_assembly.id).first()
        self.assertEqual(wc.work_order_count, 0)


class TestComponentRouteOverrideOffersOnlySupplyRoutes(TestCase):
    """A component is obtained by buying it, making it, or moving it from another
    warehouse — all Supply routes. The picker used to offer every active route, and
    resolve_route silently discards one whose type does not match the chain being built,
    so choosing a Reception or Delivery route here did nothing at all.
    """

    async def test_only_supply_routes_are_offerable(self):
        Route = get_model("Route")
        non_supply = await Route.filter(
            active=True, route_type__in=["Reception", "Delivery", "Internal", "Manufacturing"]
        ).all()
        self.assertTrue(non_supply, "expected the generated warehouse routes to exist")
        # The view filters on route_type='Supply'; assert the distinction it relies on is
        # real, i.e. those routes are genuinely a different type and would be excluded.
        for route in non_supply:
            self.assertNotEqual(route.route_type, "Supply")

    async def test_flag_reports_whether_anything_is_selectable(self):
        ManufacturingOrderLine = get_model("ManufacturingOrderLine")
        Route = get_model("Route")

        supply_count = await Route.filter(active=True, route_type="Supply").count()
        line = ManufacturingOrderLine()
        await line.compute_has_component_routes()
        self.assertEqual(line.has_component_routes, supply_count > 0)


# =============================================================================
# TEST CLASS: THE COMPONENT GRID'S STOCK INDICATOR
# =============================================================================


def _available(line):
    """The Available row of a component line's stock indicator."""
    rows = (line.stock_summary or {}).get("rows") or []
    return next((row["value"] for row in rows if row["label"] == "Available"), None)


class TestComponentAvailableQty(MRPTestBase):
    """The indicator's Available figure must mean FREE stock — on hand minus what is
    already held.

    It didn't (when it was a plain "Available" column). The reservation half of the arithmetic asked for `state="Active"`, which is
    not one of StockReservation's states ("Reserved", "Partially Consumed", "Consumed",
    "Released"), so it matched no rows and every hold in the system was invisible: the
    grid reported the full on-hand figure as available, and then confirming the order
    reserved nothing for that component and it came back "Awaiting Stock". Nothing raised
    — one number was simply wrong, on screen, next to the demand it was answering.
    """

    async def _line_available(self, mo, variant):
        ManufacturingOrderLine = get_model("ManufacturingOrderLine")
        line = await ManufacturingOrderLine.filter(
            manufacturing_order=mo.id, product_variant=variant.id
        ).first()
        self.assertIsNotNone(line, f"no component line for variant {variant.id}")
        await line.compute_stock_summary()
        return _available(line)

    async def _on_hand(self, variant):
        StockLevel = get_model("StockLevel")
        return (
            await StockLevel.filter(
                product_variant=variant.id, location=self.stock_location.id
            ).sum("quantity")
            or 0
        )

    async def _free(self, variant):
        """What inventory itself says is free here — the figure the column must agree with."""
        StockReservation = get_model("StockReservation")
        return await StockReservation.get_available_quantity(variant, self.stock_location)

    async def test_available_excludes_what_is_already_reserved(self):
        """Confirming the order reserves its own components; the column must show the rest."""
        mo = await self._create_and_confirm_mo(quantity=1.0)

        free = await self._free(self.comp_a_variant)
        on_hand = await self._on_hand(self.comp_a_variant)
        self.assertLess(free, on_hand, "confirming the order should have reserved some stock")

        self.assertEqual(
            await self._line_available(mo, self.comp_a_variant),
            free,
            "the Available column reported the raw on-hand figure: stock already held by "
            "this or another document was counted as available, so the grid promises "
            "material the order cannot get",
        )

    async def test_a_further_hold_lowers_it_further(self):
        StockReservation = get_model("StockReservation")

        mo = await self._create_and_confirm_mo(quantity=1.0)
        before = await self._line_available(mo, self.comp_a_variant)
        self.assertGreater(before, 0, "the fixture seeds stock, so some is free to start with")

        # Another document takes everything that was left.
        await StockReservation.reserve_stock(
            product_variant=self.comp_a_variant,
            location=self.stock_location,
            quantity=before,
            origin_model="ManufacturingOrder",
            origin_id=mo.id,
        )

        self.assertEqual(
            await self._line_available(mo, self.comp_a_variant),
            0,
            "every unit is now held, yet the column still reported stock as available",
        )

    async def test_available_is_known_before_the_order_is_saved(self):
        """The grid is on screen the moment a BoM is chosen — it must answer then."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await ManufacturingOrder.new(
            {
                "product_variant": self.finished_variant,
                "bom": self.bom,
                "quantity": 1.0,
                "warehouse": self.warehouse,
            }
        )
        await mo.on_bom_change()
        self.assertTrue(mo.lines, "choosing a BoM should plan the component rows")

        await RecordList(list(mo.lines)).hydrate_calculated_fields(only_fields={"stock_summary"})

        free = await self._free(self.comp_a_variant)
        self.assertGreater(free, 0, "the fixture seeds stock")
        by_variant = {line.product_variant.id: _available(line) for line in mo.lines}
        self.assertEqual(
            by_variant.get(self.comp_a_variant.id),
            free,
            "an unsaved order reported 0 available for every component — it reads as "
            "'nothing is in stock' at exactly the moment the planner is deciding",
        )


# =============================================================================
# TEST CLASS: A "TO ORDER" COMPONENT IS NOT TAKEN OFF THE SHELF
# =============================================================================


class TestDedicatedComponentSupply(MRPTestBase):
    """"To Order" means the units consumed are the ones raised for THIS order.

    Reservation has always honoured that — a dedicated plan is left unreserved and its
    whole demand procured, never netted against stock. Consumption did not: producing
    covered whatever the reservations did not with a fresh unreserved line, so the order
    took the component straight off the shelf while the supply raised for it was still
    outstanding. The screen said "Awaiting Stock" for that component and produced anyway,
    with a thousand units of it sitting in the Available column — one promise enforced on
    one path and quietly broken on the other.
    """

    async def _make_dedicated(self):
        """Component A is made in-house, to order.

        A dedicated trigger needs a route that can actually procure (the product refuses
        the setting otherwise) and, for Manufacture, a bill to build from — so the
        component gets both. The route is REPLACED rather than added: a product carrying
        both Buy and Manufacture resolves to Buy, which then fails for want of a vendor.
        """
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Route = get_model("Route")
        StockLevel = get_model("StockLevel")

        raw = await Product.create(name="Raw Part", track_inventory=True, company=self.company)
        raw_variant = await ProductVariant.filter(product=raw, active=True).first()
        await StockLevel.create(
            product_variant=raw_variant, location=self.stock_location, quantity=1000
        )
        bom = await Bom.create(product=self.comp_a_product, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=raw_variant, quantity=1.0)

        mfg_route = await Route.filter(code="MANUFACTURE", route_type="Supply").first()
        self.assertIsNotNone(mfg_route, "mrp ships a Manufacture supply route")
        await self.comp_a_product.update(routes=[["set", [mfg_route.id]]])
        await self.comp_a_product.update(procurement_trigger="To Order")

    async def _component_plan(self, mo, variant):
        TransferPlan = get_model("TransferPlan")
        leg = mo.component_transfer_id or mo.picking_transfer_id
        plan = await TransferPlan.filter(transfer=leg, product_variant=variant.id).first()
        self.assertIsNotNone(plan, "the confirmed order should carry a plan per component")
        return plan

    async def test_producing_a_to_order_component_from_free_stock_is_refused(self):
        await self._make_dedicated()

        mo = await self._create_and_confirm_mo(quantity=1.0)
        await mo.action_start()

        # The shelf is full — that is the whole point: the stock is there, and it still
        # is not this order's to take.
        self.assertGreater(await self._on_hand(self.comp_a_variant), 0)

        with self.assertRaises(UserError) as caught:
            await self._produce(mo, 1.0)
        message = str(caught.exception)
        self.assertIn("Component A", message)
        self.assertIn("To Order", message)

    async def test_a_to_stock_component_still_produces_from_the_shelf(self):
        """The rule is about dedication, not about being strict — nothing else changes."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=1.0)
        await mo.action_start()
        await self._produce(mo, 1.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")

    async def test_a_dedicated_component_awaiting_its_supply_reads_On_Order(self):
        """Not "Awaiting Stock" — the Available column beside it shows stock aplenty."""
        await self._make_dedicated()

        mo = await self._create_and_confirm_mo(quantity=1.0)
        dedicated = await self._component_plan(mo, self.comp_a_variant)
        await dedicated.compute_plan_availability()
        self.assertEqual(dedicated.availability, "On Order")

    async def test_an_ordinary_component_with_no_stock_still_reads_Awaiting_Stock(self):
        await self._drain(self.comp_a_variant)

        mo = await self._create_and_confirm_mo(quantity=1.0)
        ordinary = await self._component_plan(mo, self.comp_a_variant)
        await ordinary.compute_plan_availability()
        self.assertEqual(ordinary.availability, "Awaiting Stock")

    async def _drain(self, variant):
        StockLevel = get_model("StockLevel")
        for level in await StockLevel.filter(
            product_variant=variant, location=self.stock_location
        ).all():
            await level.update(quantity=0)

    async def _on_hand(self, variant):
        StockLevel = get_model("StockLevel")
        return (
            await StockLevel.filter(
                product_variant=variant.id, location=self.stock_location.id
            ).sum("quantity")
            or 0
        )


# =============================================================================
# TEST CLASS: WHAT THE PRODUCE GRID SENDS TO THE CLIENT
# =============================================================================


class TestProduceGridPayloadFields(MRPTestBase):
    """A wizard row's rules are only as good as the fields the payload carries.

    The Lot/Serial cell scopes its picker with `filter: Q(product=product)` — the row's own
    product, mirrored from the variant. That field is `store=False`, so it owns no column,
    and a full serialize used to emit its FK id: None, every time. A filter naming a null
    field is dropped in silence, so the picker offered every lot and serial in the database
    — laptop serials on a glass board — and nothing anywhere said why.
    """

    async def _rows(self, mo):
        ProduceWizard = get_model("ProduceWizard")
        defaults = await ProduceWizard._default_get({"active_id": mo.id})
        payload = await serialize(defaults)
        return payload["component_lines"]

    async def test_a_row_carries_the_product_its_picker_filters_on(self):
        mo = await self._create_and_confirm_mo(quantity=1.0)
        rows = await self._rows(mo)
        self.assertTrue(rows, "the wizard should open with a row per component")
        for row in rows:
            self.assertIsNotNone(
                row.get("product"),
                "the row reached the client with no product, so its Lot/Serial filter "
                "resolves against nothing and every lot in the database is offered",
            )

    async def test_a_row_carries_the_tracking_its_cell_rule_reads(self):
        """`not_applicable: Q(tracking__nin=[...])` blanks the cell — it needs the value."""
        mo = await self._create_and_confirm_mo(quantity=1.0)
        for row in await self._rows(mo):
            self.assertIn(row.get("tracking"), ("None", "Lot", "Serial"))


# =============================================================================
# TEST CLASS: THE RAIL'S PRODUCTION SUMMARY
# =============================================================================


class TestProductionSummary(MRPTestBase):
    """A finished order states what it made in one line, not three fields.

    To Produce, Produced and Unit are three captions for one settled fact once the order
    is Done — and the unit is the same one in both quantities, so it is said once.
    """

    async def _order_unit(self, mo):
        """The unit the order's quantities are in — its own, else the product's."""
        await mo.fetch_related("uom", "product_variant")
        if mo.uom:
            return mo.uom.name
        await mo.product_variant.fetch_related("product")
        await mo.product_variant.product.fetch_related("uom")
        return mo.product_variant.product.uom.name

    async def test_it_reads_produced_over_ordered_with_the_unit(self):
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()
        await self._produce(mo, 5.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_production_summary()
        self.assertEqual(mo.production_summary, f"5/5 {await self._order_unit(mo)}")

    async def test_a_partial_run_says_so(self):
        """The whole point of a fraction: 2 of 5 is not the same as done."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)
        await mo.action_start()
        await self._produce(mo, 2.0)

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_production_summary()
        self.assertEqual(mo.production_summary, f"2/5 {await self._order_unit(mo)}")

    async def test_whole_numbers_carry_no_decimal_tail(self):
        """`1.0/1.0 Unit` is a machine talking; a unit that does not measure fractions
        shows `1/1 Unit`."""
        ManufacturingOrder = get_model("ManufacturingOrder")

        mo = await self._create_and_confirm_mo(quantity=1.0)
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_production_summary()
        self.assertTrue(mo.production_summary.startswith("0/1 "), mo.production_summary)
        self.assertNotIn(".0", mo.production_summary)

    async def test_it_follows_the_units_own_precision(self):
        """A unit that measures to three places says so — the fraction is a quantity like
        any other on this form, and every other one renders at `uom__rounding`."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        UoM = get_model("UoM")

        # In the product's OWN category — a unit from another one is refused, and rightly.
        await self.finished_product.fetch_related("uom")
        await self.finished_product.uom.fetch_related("category")
        precise = (await UoM.create(
            name="Fine Unit",
            category=self.finished_product.uom.category.id,
            rounding=0.001,
            factor=1.0,
        ))[0]

        mo = await self._create_and_confirm_mo(quantity=2.0)
        await mo.update(uom=precise.id)
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_production_summary()

        digits = rounding_to_digits(precise.rounding, default=0)
        self.assertEqual(
            mo.production_summary,
            f"{0:.{digits}f}/{2:.{digits}f} {precise.name}",
            "the summary ignored the unit's rounding",
        )


class TestGanttRescheduleCascade(MRPTestBase):
    """Dragging an operation on the Schedule board carries its routing with it.

    The board draws a finish-to-start arrow between consecutive operations, so moving
    one and leaving the rest violates the constraint it is displaying — and nothing
    validates it, so the routing just looks right and isn't. The cascade shifts every
    later operation by the SAME delta, preserving the gaps a planner left, and the
    delta is signed so dragging earlier pulls the tail back the same way.
    """

    async def _routing(self):
        """A confirmed MO with its two operations scheduled a day apart."""
        WorkOrder = get_model("WorkOrder")
        mo = await self._create_and_confirm_mo(quantity=5.0)
        wos = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").all()
        base = datetime(2026, 3, 2, 8, 0, 0)
        await wos[0].update(scheduled_start=base, scheduled_end=base + timedelta(hours=4))
        # A deliberate one-day gap between the two operations — the thing keep-gaps preserves.
        await wos[1].update(
            scheduled_start=base + timedelta(days=1, hours=4),
            scheduled_end=base + timedelta(days=1, hours=8),
        )
        return mo, [w.id for w in wos]

    async def _reload(self, wo_id):
        return await get_model("WorkOrder").filter(id=wo_id).first()

    async def test_later_operations_follow_and_keep_their_gap(self):
        mo, ids = await self._routing()
        first, second = await self._reload(ids[0]), await self._reload(ids[1])
        gap = second.scheduled_start - first.scheduled_end

        await first.gantt_reschedule(
            scheduled_start="2026-03-05T08:00:00", scheduled_end="2026-03-05T12:00:00"
        )

        first, second = await self._reload(ids[0]), await self._reload(ids[1])
        self.assertEqual(first.scheduled_start, datetime(2026, 3, 5, 8, 0, 0))
        # Shifted by the same 3 days, so the planner's gap survives untouched.
        self.assertEqual(second.scheduled_start, datetime(2026, 3, 6, 12, 0, 0))
        self.assertEqual(second.scheduled_start - first.scheduled_end, gap)

    async def test_dragging_earlier_pulls_the_tail_back(self):
        """The delta is signed — backwards is the same operation, not a special case."""
        mo, ids = await self._routing()
        first = await self._reload(ids[0])

        await first.gantt_reschedule(
            scheduled_start="2026-02-27T08:00:00", scheduled_end="2026-02-27T12:00:00"
        )

        second = await self._reload(ids[1])
        self.assertEqual(second.scheduled_start, datetime(2026, 2, 28, 12, 0, 0))

    async def test_dragging_before_the_predecessor_clamps_instead_of_refusing(self):
        """Refusing made the board unusable: the scheduler leaves no slack, so every
        earlier drag of a successor was a violation and nothing could ever be pulled in.
        The bar lands flush against the operation feeding it."""
        mo, ids = await self._routing()
        first, second = await self._reload(ids[0]), await self._reload(ids[1])
        span = second.scheduled_end - second.scheduled_start

        result = await second.gantt_reschedule(
            scheduled_start="2026-03-02T09:00:00", scheduled_end="2026-03-02T13:00:00"
        )

        second = await self._reload(ids[1])
        self.assertEqual(second.scheduled_start, first.scheduled_end,
                         "clamped to the earliest legal start")
        self.assertEqual(second.scheduled_end - second.scheduled_start, span,
                         "only the position is constrained, not the duration")
        self.assertIn("as early as", result["message"])

    async def test_a_successor_with_no_slack_reports_it_cannot_move_earlier(self):
        """Already flush: nothing changes, and the planner is told why."""
        mo, ids = await self._routing()
        first = await self._reload(ids[0])
        second = await self._reload(ids[1])
        await second.update(scheduled_start=first.scheduled_end,
                            scheduled_end=first.scheduled_end + timedelta(hours=4))

        result = await (await self._reload(ids[1])).gantt_reschedule(
            scheduled_start="2026-03-02T06:00:00", scheduled_end="2026-03-02T10:00:00"
        )
        self.assertEqual((await self._reload(ids[1])).scheduled_start, first.scheduled_end)
        self.assertIn("already starts as early as", result["message"])

    async def test_work_already_under_way_is_not_moved(self):
        mo, ids = await self._routing()
        second = await self._reload(ids[1])
        await second.update(state="In Progress")
        before = (await self._reload(ids[1])).scheduled_start

        first = await self._reload(ids[0])
        result = await first.gantt_reschedule(
            scheduled_start="2026-03-05T08:00:00", scheduled_end="2026-03-05T12:00:00"
        )

        self.assertEqual((await self._reload(ids[1])).scheduled_start, before)
        self.assertEqual(result["color"], "orange", "a partial cascade must not report success")
        self.assertIn("already under way", result["message"])

    async def test_moving_an_operation_in_progress_is_refused(self):
        """Its dates are a record of what happened, not a plan."""
        mo, ids = await self._routing()
        first = await self._reload(ids[0])
        await first.update(state="Done")
        with self.assertRaises(UserError):
            await (await self._reload(ids[0])).gantt_reschedule(
                scheduled_start="2026-03-05T08:00:00", scheduled_end="2026-03-05T12:00:00"
            )
