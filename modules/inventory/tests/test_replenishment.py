# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestReplenishmentRule(TestCase):
    """Test ReplenishmentRule model."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.input_loc = await Location.create(
            name="Input",
            location_type="Storage",
        )

        self.output_loc = await Location.create(
            name="Output",
            location_type="Storage",
        )

        self.stock_loc = await Location.create(
            name="Stock",
            location_type="Storage",
        )

        self.warehouse = await Warehouse.create(
            name="Main Warehouse",
            code="MAIN-RP",
            location_input=self.input_loc,
            location_output=self.output_loc,
            location_stock=self.stock_loc,
        )

        # Update location to point to warehouse
        await self.stock_loc.update(warehouse=self.warehouse)

        self.product_variant = await ProductVariant.filter(identifier="demo_variant_mech_keyboard").first()
        if self.product_variant:
            await self.product_variant.fetch_related("product")
            self.product = self.product_variant.product
        else:
            self.product = await Product.create(
                name="Replenishable Product",
                track_inventory=True,
                tracking="None",
            )
            self.product_variant = await ProductVariant.filter(product=self.product).first()

    async def test_create_replenishment_rule(self):
        """Test creating a replenishment rule."""
        ReplenishmentRule = get_model("ReplenishmentRule")

        rule = await ReplenishmentRule.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            minimum_qty=10,
            maximum_qty=100,
            replenish_method="Buy",
        )

        self.assertIsNotNone(rule.id)
        self.assertEqual(rule.minimum_qty, 10)
        self.assertEqual(rule.maximum_qty, 100)

    async def test_needs_replenishment_when_low(self):
        """Test needs_replenishment is true when stock is low."""
        ReplenishmentRule = get_model("ReplenishmentRule")
        StockLevel = get_model("StockLevel")

        # Create stock level with low stock
        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            quantity=5,
        )

        rule = await ReplenishmentRule.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            minimum_qty=10,
            maximum_qty=100,
            replenish_method="Buy",
        )

        # Reload to get computed fields
        rule = await ReplenishmentRule.filter(id=rule.id).first()

        self.assertEqual(rule.current_qty, 5)
        self.assertTrue(rule.needs_replenishment)

    async def test_reorder_filter_finds_a_rule_nobody_opened(self):
        """The stored flag must be right in the COLUMN, not just once someone looks.

        The "Needs Replenishment" filter is a SQL `WHERE needs_replenishment = true`, so it
        reads the column directly and no calculate method runs first. The flag used to be
        written from inside `compute_current_qty`, which meant it only became true for rules
        somebody had already opened — a rule that fell below its minimum was invisible to the
        very filter that exists to surface it. Stock movement now maintains the column, so
        this query finds it without anything having read the rule.
        """
        ReplenishmentRule = get_model("ReplenishmentRule")
        StockLevel = get_model("StockLevel")

        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            quantity=50,
        )
        rule = await ReplenishmentRule.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            minimum_qty=10,
            maximum_qty=100,
            replenish_method="Buy",
        )

        # Well stocked: the filter must NOT surface it.
        surfaced = await ReplenishmentRule.filter(needs_replenishment=True, id=rule.id).all()
        self.assertEqual(len(surfaced), 0)

        # Stock falls below the minimum. Nothing reads the rule — only the quant moves.
        level = await StockLevel.filter(
            product_variant=self.product_variant, location=self.stock_loc
        ).first()
        await level.update(quantity=2)

        # The filter alone must find it, with no calculate having run.
        surfaced = await ReplenishmentRule.filter(needs_replenishment=True, id=rule.id).all()
        self.assertEqual(
            len(surfaced),
            1,
            "the reorder filter did not surface a rule that fell below its minimum — the "
            "stored column is stale, so the flag is only right for rules someone opened",
        )

    async def test_calculating_does_not_write(self):
        """Reading the list must not write to the database.

        `compute_current_qty` used to `update()` the record it had just calculated, so simply
        rendering the replenishment list wrote a row per line. Calculating is a read.
        """
        ReplenishmentRule = get_model("ReplenishmentRule")
        StockLevel = get_model("StockLevel")

        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            quantity=5,
        )
        rule = await ReplenishmentRule.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            minimum_qty=10,
            maximum_qty=100,
            replenish_method="Buy",
        )
        before = (await ReplenishmentRule.filter(id=rule.id).first()).updated_date

        # Read the calculated fields the way a list render does.
        fresh = await ReplenishmentRule.filter(id=rule.id).first()
        self.assertEqual(fresh.current_qty, 5)
        self.assertTrue(fresh.needs_replenishment)

        after = (await ReplenishmentRule.filter(id=rule.id).first()).updated_date
        self.assertEqual(before, after, "calculating the rule wrote to the database")

    async def test_no_replenishment_when_stocked(self):
        """Test needs_replenishment is false when stock is adequate."""
        ReplenishmentRule = get_model("ReplenishmentRule")
        StockLevel = get_model("StockLevel")

        # Create stock level with adequate stock
        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            quantity=50,
        )

        rule = await ReplenishmentRule.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            minimum_qty=10,
            maximum_qty=100,
            replenish_method="Buy",
        )

        rule = await ReplenishmentRule.filter(id=rule.id).first()

        self.assertEqual(rule.current_qty, 50)
        self.assertFalse(rule.needs_replenishment)

    async def test_suggested_qty_calculation(self):
        """Test suggested quantity calculation."""
        ReplenishmentRule = get_model("ReplenishmentRule")
        StockLevel = get_model("StockLevel")

        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            quantity=5,
        )

        rule = await ReplenishmentRule.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            minimum_qty=10,
            maximum_qty=100,
            replenish_method="Buy",
        )

        rule = await ReplenishmentRule.filter(id=rule.id).first()

        # suggested_qty = maximum_qty - current_qty = 100 - 5 = 95
        self.assertEqual(rule.suggested_qty, 95)

    async def test_suggested_qty_with_multiple(self):
        """Test suggested quantity respects quantity_multiple."""
        ReplenishmentRule = get_model("ReplenishmentRule")
        StockLevel = get_model("StockLevel")

        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            quantity=5,
        )

        rule = await ReplenishmentRule.create(
            product_variant=self.product_variant,
            location=self.stock_loc,
            minimum_qty=10,
            maximum_qty=100,
            quantity_multiple=25,
            replenish_method="Buy",
        )

        rule = await ReplenishmentRule.filter(id=rule.id).first()

        # suggested = 95, rounded up to multiple of 25 = 100
        self.assertEqual(rule.suggested_qty, 100)


class TestReplenishmentTransfer(TestCase):
    """Test replenishment via transfer method."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")

        # Source warehouse
        self.src_input = await Location.create(
            name="Source Input",
            location_type="Storage",
        )
        self.src_output = await Location.create(
            name="Source Output",
            location_type="Storage",
        )
        self.src_stock = await Location.create(
            name="Source Stock",
            location_type="Storage",
        )
        self.source_warehouse = await Warehouse.create(
            name="Source Warehouse",
            code="SRC-WH",
            location_input=self.src_input,
            location_output=self.src_output,
            location_stock=self.src_stock,
        )
        await self.src_stock.update(warehouse=self.source_warehouse)

        # Destination warehouse
        self.dest_input = await Location.create(
            name="Dest Input",
            location_type="Storage",
        )
        self.dest_output = await Location.create(
            name="Dest Output",
            location_type="Storage",
        )
        self.dest_stock = await Location.create(
            name="Dest Stock",
            location_type="Storage",
        )
        self.dest_warehouse = await Warehouse.create(
            name="Dest Warehouse",
            code="DST-WH",
            location_input=self.dest_input,
            location_output=self.dest_output,
            location_stock=self.dest_stock,
        )
        await self.dest_stock.update(warehouse=self.dest_warehouse)

        # Create internal transfer type
        self.transfer_type = await TransferType.create(
            name="Internal Transfer",
            code="INT-RPT",
            direction="Internal",
            move_type="Internal",
            default_source_location=self.src_stock,
            default_dest_location=self.dest_stock,
        )

        self.product = await Product.create(
            name="Transfer Product",
            track_inventory=True,
            tracking="None",
        )
        self.product_variant = await ProductVariant.filter(product=self.product).first()

        # Create stock at source
        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.src_stock,
            quantity=200,
        )

    async def test_run_replenishment_transfer(self):
        """Test running replenishment creates transfer."""
        ReplenishmentRule = get_model("ReplenishmentRule")
        Transfer = get_model("Transfer")
        StockLevel = get_model("StockLevel")

        # Create stock level at destination with low stock
        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.dest_stock,
            quantity=5,
        )

        rule = await ReplenishmentRule.create(
            product_variant=self.product_variant,
            location=self.dest_stock,
            minimum_qty=10,
            maximum_qty=50,
            replenish_method="Transfer",
            source_location=self.src_stock,
        )

        await rule.action_run_replenishment()

        # Check transfer was created
        transfers = await Transfer.filter(
            source_location=self.src_stock,
            dest_location=self.dest_stock,
        ).all()

        self.assertNotEmpty(transfers)

    async def test_run_replenishment_buy_raises(self):
        """Test that Buy method raises not implemented."""
        ReplenishmentRule = get_model("ReplenishmentRule")
        StockLevel = get_model("StockLevel")

        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.dest_stock,
            quantity=5,
        )

        rule = await ReplenishmentRule.create(
            product_variant=self.product_variant,
            location=self.dest_stock,
            minimum_qty=10,
            maximum_qty=50,
            replenish_method="Buy",
        )

        # Buy method should raise UserError (not implemented in inventory module)
        with self.assertRaises(Exception):
            await rule.action_run_replenishment()

    async def test_run_replenishment_not_needed(self):
        """Test that replenishment does nothing when not needed."""
        ReplenishmentRule = get_model("ReplenishmentRule")
        StockLevel = get_model("StockLevel")
        Transfer = get_model("Transfer")

        # Adequate stock at destination
        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.dest_stock,
            quantity=50,
        )

        rule = await ReplenishmentRule.create(
            product_variant=self.product_variant,
            location=self.dest_stock,
            minimum_qty=10,
            maximum_qty=50,
            replenish_method="Transfer",
            source_location=self.src_stock,
        )

        # Count transfers before
        before_count = await Transfer.filter().count()

        await rule.action_run_replenishment()

        # Count transfers after - should be same
        after_count = await Transfer.filter().count()
        self.assertEqual(before_count, after_count)

    async def test_a_second_run_counts_the_transfer_the_first_raised(self):
        """A rule orders against its FORECAST, not on hand.

        Sizing from on hand alone ignored what the last run had already raised, so the
        daily job raised the same shortfall again on every run until the goods arrived.
        """
        ReplenishmentRule = get_model("ReplenishmentRule")
        Transfer = get_model("Transfer")
        StockLevel = get_model("StockLevel")

        await StockLevel.create(product_variant=self.product_variant, location=self.dest_stock, quantity=5)
        rule = await ReplenishmentRule.create(
            product_variant=self.product_variant,
            location=self.dest_stock,
            minimum_qty=10,
            maximum_qty=50,
            replenish_method="Transfer",
            source_location=self.src_stock,
        )

        await rule.action_run_replenishment()
        first = await Transfer.filter(source_location=self.src_stock, dest_location=self.dest_stock).count()
        self.assertEqual(first, 1)

        rule = await ReplenishmentRule.filter(id=rule.id).first()
        await rule.compute_suggested_qty()
        self.assertEqual(rule.forecasted_qty, 50, "the open transfer's 45 is on its way")
        self.assertEqual(rule.suggested_qty, 0)

        result = await rule.action_run_replenishment()
        self.assertEqual(result["type"], "notify", "an already-covered shortfall is reported")
        again = await Transfer.filter(source_location=self.src_stock, dest_location=self.dest_stock).count()
        self.assertEqual(again, 1, "the second run ordered the same shortfall again")

    async def test_scheduled_run_keeps_the_reason_a_rule_cannot_run(self):
        """No silent skip: a rule the job cannot act on says why, on the rule."""
        ReplenishmentRule = get_model("ReplenishmentRule")
        StockLevel = get_model("StockLevel")

        await StockLevel.create(product_variant=self.product_variant, location=self.dest_stock, quantity=5)
        rule = await ReplenishmentRule.create(
            product_variant=self.product_variant,
            location=self.dest_stock,
            minimum_qty=10,
            maximum_qty=50,
            replenish_method="Transfer",
        )

        await ReplenishmentRule.run_scheduled_replenishment()
        rule = await ReplenishmentRule.filter(id=rule.id).first()
        self.assertTrue(rule.replenishment_issue, "the job skipped the rule without saying why")
        self.assertIn("Source Location", rule.replenishment_issue)

        # Fixed: the next run gets through and the reason goes away.
        await rule.update(source_location=self.src_stock)
        await ReplenishmentRule.run_scheduled_replenishment()
        rule = await ReplenishmentRule.filter(id=rule.id).first()
        self.assertFalse(rule.replenishment_issue)


class TestReplenishmentMethodChoice(TestCase):
    """The method is derived from what the installed modules can carry out."""

    async def test_available_methods_follow_the_supply_actions(self):
        ReplenishmentRule = get_model("ReplenishmentRule")
        RouteStep = get_model("RouteStep")
        supply_actions = set(RouteStep.get_fields()["action"].choices)
        available = ReplenishmentRule.available_replenish_methods()

        self.assertIn("Transfer", available)
        for method in ("Buy", "Manufacture"):
            self.assertEqual(method in available, method in supply_actions)

        rule = await ReplenishmentRule.new({})
        await rule.compute_show_replenishment_method()
        self.assertEqual(rule.show_replenishment_method, len(available) > 1)
        self.assertEqual(rule.replenish_method, "Buy" if "Buy" in available else "Transfer")
