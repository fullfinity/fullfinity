from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestTransferType(TestCase):
    """Test TransferType model."""

    async def test_create_transfer_type(self):
        """Test creating a transfer type."""
        TransferType = get_model("TransferType")
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")

        company = await Company.create(name="Test Company TT")

        warehouse = await Warehouse.create(
            name="Test Warehouse TT",
            code="TEST-WH-TT",
            company=company,
        )

        src = await Location.create(
            name="Supplier",
            location_type="Supplier",
        )

        dest = await Location.create(
            name="Stock",
            location_type="Storage",
        )

        transfer_type = await TransferType.create(
            name="Receipts",
            code="IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=warehouse,
            default_source_location=src,
            default_dest_location=dest,
        )

        self.assertIsNotNone(transfer_type.id)
        self.assertEqual(transfer_type.name, "Receipts")
        self.assertEqual(transfer_type.direction, "Inbound")


class TestTransfer(TestCase):
    """Test Transfer model and workflow."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")

        self.company = await Company.create(name="Test Company OP")

        self.src_location = await Location.create(
            name="Supplier Location",
            location_type="Supplier",
        )

        self.dest_location = await Location.create(
            name="Stock Location",
            location_type="Storage",
        )

        self.warehouse = await Warehouse.create(
            name="Test Warehouse",
            code="TEST-WH",
            company=self.company,
        )

        self.transfer_type = await TransferType.create(
            name="Test Receipts",
            code="TEST-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.src_location,
            default_dest_location=self.dest_location,
        )

        self.product = await Product.create(
            name="Test Transfer Product",
            track_inventory=True,
            tracking="None",
        )
        self.product_variant = await ProductVariant.filter(product=self.product).first()

    async def test_create_transfer(self):
        """Test creating a transfer."""
        Transfer = get_model("Transfer")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )

        self.assertIsNotNone(transfer.id)
        self.assertEqual(transfer.state, "Draft")

    async def test_transfer_workflow_confirm(self):
        """Test confirming a transfer."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=10,
        )

        await transfer.action_confirm()

        transfer = await Transfer.filter(id=transfer.id).first()
        # Receipts go directly to Ready since they don't need stock reservation
        self.assertIn(transfer.state, ["Waiting", "Ready"])

    async def test_transfer_workflow_validate(self):
        """Test validating a transfer creates transfer moves."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferMove = get_model("TransferMove")
        StockLevel = get_model("StockLevel")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=10,
        )

        await transfer.action_confirm()

        # Set done_qty on the created line
        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(done_qty=10)

        await transfer.action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

        # Check transfer move was created
        moves = await TransferMove.filter(origin=transfer.name).all()
        self.assertNotEmpty(moves)

        # Check stock level was created/updated
        stock_level = await StockLevel.filter(
            product_variant=self.product_variant,
            location=self.dest_location,
        ).first()
        self.assertIsNotNone(stock_level)
        self.assertEqual(stock_level.quantity, 10)

    async def test_transfer_cancel(self):
        """Test cancelling a transfer."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=10,
        )

        await transfer.action_confirm()
        await transfer.action_cancel()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Cancelled")

    async def test_transfer_reset_to_draft(self):
        """Test resetting cancelled transfer to draft."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=10,
        )

        await transfer.action_confirm()
        await transfer.action_cancel()
        await transfer.action_draft()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Draft")


class TestTransferLine(TestCase):
    """Test TransferLine model."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Transfer = get_model("Transfer")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")

        company = await Company.create(name="Test Company OL")

        src = await Location.create(
            name="Source",
            location_type="Supplier",
        )

        dest = await Location.create(
            name="Dest",
            location_type="Storage",
        )

        warehouse = await Warehouse.create(
            name="Test Warehouse OL",
            code="TEST-WH-OL",
            company=company,
        )

        transfer_type = await TransferType.create(
            name="Test Template",
            code="TEST-OL",
            direction="Inbound",
            move_type="Receipt",
            warehouse=warehouse,
            default_source_location=src,
            default_dest_location=dest,
        )

        self.transfer = await Transfer.create(
            transfer_type=transfer_type,
            warehouse=warehouse,
            source_location=src,
            dest_location=dest,
        )

        self.product = await Product.create(
            name="Test Product OL",
            track_inventory=True,
            tracking="None",
        )
        self.product_variant = await ProductVariant.filter(product=self.product).first()

    async def test_create_transfer_line(self):
        """Test creating a transfer line."""
        TransferLine = get_model("TransferLine")

        line = await TransferLine.create(
            transfer=self.transfer,
            product_variant=self.product_variant,
            planned_qty=5,
        )

        self.assertIsNotNone(line.id)
        self.assertEqual(line.planned_qty, 5)

    async def test_transfer_line_quantity_validation(self):
        """Test that quantity must be positive."""
        TransferLine = get_model("TransferLine")

        with self.assertRaises(Exception):
            await TransferLine.create(
                transfer=self.transfer,
                product_variant=self.product_variant,
                planned_qty=-5,
            )
