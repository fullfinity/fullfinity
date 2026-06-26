from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import UserError, get_model


class TestInventoryCount(TestCase):
    """Test InventoryCount model and workflow."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")

        self.location = await Location.create(
            name="Stock Location",
            location_type="Storage",
        )

        self.product_variant = await ProductVariant.filter(identifier="demo_variant_ergo_chair").first()
        if self.product_variant:
            await self.product_variant.fetch_related("product")
            self.product = self.product_variant.product
        else:
            self.product = await Product.create(
                name="Countable Product",
                track_inventory=True,
                tracking="None",
            )
            self.product_variant = await ProductVariant.filter(product=self.product).first()

        # Create initial stock_level
        self.stock_level = await StockLevel.create(
            product_variant=self.product_variant,
            location=self.location,
            quantity=100,
        )

    async def test_create_inventory_count(self):
        """Test creating an inventory count."""
        InventoryCount = get_model("InventoryCount")

        count = await InventoryCount.create(
            name="Test Count",
            location=self.location,
            count_type="Partial",
        )

        self.assertIsNotNone(count.id)
        self.assertEqual(count.state, "Draft")

    async def test_inventory_count_start_populates_lines(self):
        """Test that starting a count populates lines from current stock."""
        InventoryCount = get_model("InventoryCount")
        InventoryCountLine = get_model("InventoryCountLine")

        count = await InventoryCount.create(
            name="Test Count",
            location=self.location,
            count_type="Full",
            product_filter="All",
        )

        await count.action_start()

        count = await InventoryCount.filter(id=count.id).first()
        self.assertEqual(count.state, "In Progress")

        # Check lines were created
        lines = await InventoryCountLine.filter(inventory_count=count).all()
        self.assertNotEmpty(lines)

        # Find our product's line
        product_line = None
        for line in lines:
            await line.fetch_related("product_variant")
            if line.product_variant.id == self.product_variant.id:
                product_line = line
                break

        self.assertIsNotNone(product_line)
        self.assertEqual(product_line.expected_qty, 100)

    async def test_inventory_count_validation_creates_adjustments(self):
        """Test that validating a count creates adjustment moves."""
        InventoryCount = get_model("InventoryCount")
        InventoryCountLine = get_model("InventoryCountLine")
        StockLevel = get_model("StockLevel")

        count = await InventoryCount.create(
            name="Test Count",
            location=self.location,
            count_type="Full",
            product_filter="All",
        )

        await count.action_start()

        # Update count line with different quantity
        line = await InventoryCountLine.filter(inventory_count=count).first()
        await line.update(counted_qty=95)  # 5 less than theoretical

        await count.action_validate()

        count = await InventoryCount.filter(id=count.id).first()
        self.assertEqual(count.state, "Done")

        # Check stock level was adjusted
        stock_level = await StockLevel.filter(
            product_variant=self.product_variant,
            location=self.location,
        ).first()
        self.assertEqual(stock_level.quantity, 95)

    async def test_inventory_count_cancel(self):
        """Test cancelling an inventory count."""
        InventoryCount = get_model("InventoryCount")

        count = await InventoryCount.create(
            name="Test Count",
            location=self.location,
            count_type="Full",
        )

        await count.action_start()
        await count.action_cancel()

        count = await InventoryCount.filter(id=count.id).first()
        self.assertEqual(count.state, "Cancelled")

    async def test_inventory_count_by_owner(self):
        """Count lines should split by owner when enabled."""
        Contact = get_model("Contact")
        InventoryCount = get_model("InventoryCount")
        InventoryCountLine = get_model("InventoryCountLine")
        StockLevel = get_model("StockLevel")

        owner = await Contact.create(name="Consignment Owner")

        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.location,
            quantity=10,
            owner=owner,
        )

        count = await InventoryCount.create(
            name="Owner Count",
            location=self.location,
            count_type="Full",
            product_filter="All",
            count_by_owner=True,
        )

        await count.action_start()

        line = await InventoryCountLine.filter(inventory_count=count, owner=owner).first()
        self.assertIsNotNone(line)
        self.assertEqual(line.expected_qty, 10)

    async def test_inventory_count_freeze_blocks_transfers(self):
        """Frozen counts should block transfers from frozen locations."""
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        InventoryCount = get_model("InventoryCount")

        company = await Company.create(name="Freeze Co")
        warehouse = await Warehouse.create(
            name="Freeze WH",
            code="FRZ-WH",
            company=company,
            delivery_steps="Two-Step",
        )
        await warehouse.fetch_related("location_stock", "location_output")

        count = await InventoryCount.create(
            name="Freeze Count",
            location=warehouse.location_stock,
            count_type="Full",
            freeze_stock=True,
        )
        await count.action_start()

        internal_tt = await TransferType.get_internal_transfer_type(warehouse=warehouse)

        transfer = await Transfer.create(
            transfer_type=internal_tt,
            warehouse=warehouse,
            source_location=warehouse.location_stock,
            dest_location=warehouse.location_output,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=1,
        )

        with self.assertRaises(UserError):
            await transfer.action_confirm()

    async def test_inventory_aging_report_rebuild(self):
        """Aging report should include on-hand stock."""
        InventoryAgingReport = get_model("InventoryAgingReport")

        created = await InventoryAgingReport.rebuild()
        self.assertGreaterEqual(created, 1)

        entry = await InventoryAgingReport.filter(
            product_variant=self.product_variant,
            location=self.location,
        ).first()
        self.assertIsNotNone(entry)


class TestScrapOrder(TestCase):
    """Test ScrapOrder model and workflow."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")

        self.location = await Location.create(
            name="Stock Location",
            location_type="Storage",
        )

        self.product = await Product.create(
            name="Scrappable Product",
            track_inventory=True,
            tracking="None",
            cost_price=10.0,
        )
        self.product_variant = await ProductVariant.filter(product=self.product).first()

        # Create initial stock_level
        self.stock_level = await StockLevel.create(
            product_variant=self.product_variant,
            location=self.location,
            quantity=50,
        )

    async def test_create_scrap_order(self):
        """Test creating a scrap order."""
        ScrapOrder = get_model("ScrapOrder")

        scrap = await ScrapOrder.create(
            product_variant=self.product_variant,
            quantity=5,
            source_location=self.location,
            reason="Damaged",
        )

        self.assertIsNotNone(scrap.id)
        self.assertEqual(scrap.state, "Draft")
        self.assertEqual(scrap.reason, "Damaged")

    async def test_scrap_order_validate(self):
        """Test validating a scrap order reduces stock."""
        ScrapOrder = get_model("ScrapOrder")
        StockLevel = get_model("StockLevel")
        TransferMove = get_model("TransferMove")

        scrap = await ScrapOrder.create(
            product_variant=self.product_variant,
            quantity=5,
            source_location=self.location,
            reason="Damaged",
        )

        await scrap.action_validate()

        scrap = await ScrapOrder.filter(id=scrap.id).first()
        self.assertEqual(scrap.state, "Done")
        self.assertIsNotNone(scrap.scrap_date)

        # Check stock level was reduced
        stock_level = await StockLevel.filter(
            product_variant=self.product_variant,
            location=self.location,
        ).first()
        self.assertEqual(stock_level.quantity, 45)

        # Check transfer move was created
        moves = await TransferMove.filter(origin=scrap.name).all()
        self.assertNotEmpty(moves)

    async def test_scrap_order_insufficient_quantity(self):
        """Test that scrap fails with insufficient stock."""
        ScrapOrder = get_model("ScrapOrder")

        scrap = await ScrapOrder.create(
            product_variant=self.product_variant,
            quantity=100,  # More than available (50)
            source_location=self.location,
            reason="Damaged",
        )

        with self.assertRaises(Exception):
            await scrap.action_validate()

    async def test_scrap_order_quantity_validation(self):
        """Test that scrap quantity must be positive."""
        ScrapOrder = get_model("ScrapOrder")

        with self.assertRaises(Exception):
            await ScrapOrder.create(
                product_variant=self.product_variant,
                quantity=-5,
                source_location=self.location,
                reason="Damaged",
            )

    async def test_scrap_order_cost_calculation(self):
        """Test scrap order cost calculation."""
        ScrapOrder = get_model("ScrapOrder")

        scrap = await ScrapOrder.create(
            product_variant=self.product_variant,
            quantity=5,
            source_location=self.location,
            reason="Damaged",
        )

        # Reload to get computed fields
        scrap = await ScrapOrder.filter(id=scrap.id).first()

        # unit_cost should come from product cost_price
        # total_cost = quantity * unit_cost
        self.assertEqual(scrap.total_cost, 50.0)  # 5 * 10.0


class TestScrapOrderWithLot(TestCase):
    """Test ScrapOrder with lot tracking."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        self.location = await Location.create(
            name="Stock Location",
            location_type="Storage",
        )

        self.product = await Product.create(
            name="Lot Tracked Scrappable",
            track_inventory=True,
            tracking="Lot",
        )
        self.product_variant = await ProductVariant.filter(product=self.product).first()

        self.lot = await Lot.create(
            name="LOT-SCRAP-001",
            product=self.product,
            lot_type="Lot",
        )

        # Create initial stock_level with lot
        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.location,
            lot=self.lot,
            quantity=20,
        )

    async def test_scrap_with_lot(self):
        """Test scrapping product with lot tracking."""
        ScrapOrder = get_model("ScrapOrder")
        StockLevel = get_model("StockLevel")

        scrap = await ScrapOrder.create(
            product_variant=self.product_variant,
            quantity=5,
            source_location=self.location,
            lot=self.lot,
            reason="Expired",
        )

        await scrap.action_validate()

        # Check lot-specific stock_level was reduced
        stock_level = await StockLevel.filter(
            product_variant=self.product_variant,
            location=self.location,
            lot=self.lot,
        ).first()
        self.assertEqual(stock_level.quantity, 15)

    async def test_scrap_lot_required_for_tracked(self):
        """Test that lot is required for tracked products."""
        ScrapOrder = get_model("ScrapOrder")

        scrap = await ScrapOrder.create(
            product_variant=self.product_variant,
            quantity=5,
            source_location=self.location,
            # No lot specified
            reason="Damaged",
        )

        with self.assertRaises(Exception):
            await scrap.action_validate()
