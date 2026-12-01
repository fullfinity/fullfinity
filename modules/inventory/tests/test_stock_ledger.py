# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestStockLedger(TestCase):
    """Test StockLedger model."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Product = get_model("Product")

        self.location = await Location.create(
            name="Stock Location",
            location_type="Storage",
        )

        ProductVariant = get_model("ProductVariant")
        variant = await ProductVariant.filter(identifier="demo_variant_standing_desk").first()
        if variant:
            await variant.fetch_related("product")
            self.product = variant.product
        else:
            self.product = await Product.create(
                name="Ledger Test Product",
                track_inventory=True,
                tracking="None",
            )

    async def test_create_ledger_entry(self):
        """Test creating a ledger entry via helper method."""
        StockLedger = get_model("StockLedger")

        entry = await StockLedger.create_entry(
            product=self.product,
            location=self.location,
            quantity_in=100,
            transaction_type="Receipt",
            reference="TEST-001",
        )

        self.assertIsNotNone(entry.id)
        self.assertEqual(entry.quantity_in, 100)
        self.assertEqual(entry.quantity_out, 0)
        self.assertEqual(entry.quantity_change, 100)
        self.assertEqual(entry.running_balance, 100)

    async def test_running_balance_accumulates(self):
        """Test that running balance accumulates correctly."""
        StockLedger = get_model("StockLedger")

        # First entry: +100
        entry1 = await StockLedger.create_entry(
            product=self.product,
            location=self.location,
            quantity_in=100,
            transaction_type="Receipt",
        )
        self.assertEqual(entry1.running_balance, 100)

        # Second entry: +50
        entry2 = await StockLedger.create_entry(
            product=self.product,
            location=self.location,
            quantity_in=50,
            transaction_type="Receipt",
        )
        self.assertEqual(entry2.running_balance, 150)

        # Third entry: -30
        entry3 = await StockLedger.create_entry(
            product=self.product,
            location=self.location,
            quantity_out=30,
            transaction_type="Delivery",
        )
        self.assertEqual(entry3.running_balance, 120)

    async def test_ledger_immutable_no_update(self):
        """Test that ledger entries cannot be modified."""
        StockLedger = get_model("StockLedger")

        entry = await StockLedger.create_entry(
            product=self.product,
            location=self.location,
            quantity_in=100,
            transaction_type="Receipt",
        )

        with self.assertRaises(Exception):
            entry.quantity_in = 200
            await entry.save()

    async def test_ledger_immutable_no_delete(self):
        """Test that ledger entries cannot be deleted."""
        StockLedger = get_model("StockLedger")

        entry = await StockLedger.create_entry(
            product=self.product,
            location=self.location,
            quantity_in=100,
            transaction_type="Receipt",
        )

        with self.assertRaises(Exception):
            await entry.delete()

    async def test_ledger_entry_with_lot(self):
        """Test ledger entries track lot separately."""
        StockLedger = get_model("StockLedger")
        Lot = get_model("Lot")
        Product = get_model("Product")

        lot_product = await Product.create(
            name="Lot Tracked Product",
            track_inventory=True,
            tracking="Lot",
        )

        lot1 = await Lot.create(
            name="LOT-A",
            product=lot_product,
            lot_type="Lot",
        )

        lot2 = await Lot.create(
            name="LOT-B",
            product=lot_product,
            lot_type="Lot",
        )

        # Add stock to lot 1
        entry1 = await StockLedger.create_entry(
            product=lot_product,
            location=self.location,
            lot=lot1,
            quantity_in=50,
            transaction_type="Receipt",
        )
        self.assertEqual(entry1.running_balance, 50)

        # Add stock to lot 2
        entry2 = await StockLedger.create_entry(
            product=lot_product,
            location=self.location,
            lot=lot2,
            quantity_in=30,
            transaction_type="Receipt",
        )
        # Lot 2 has its own running balance
        self.assertEqual(entry2.running_balance, 30)

        # Add more to lot 1
        entry3 = await StockLedger.create_entry(
            product=lot_product,
            location=self.location,
            lot=lot1,
            quantity_in=20,
            transaction_type="Receipt",
        )
        # Lot 1 now has 70
        self.assertEqual(entry3.running_balance, 70)

    async def test_ledger_cost_tracking(self):
        """Test that ledger tracks costs."""
        StockLedger = get_model("StockLedger")

        entry = await StockLedger.create_entry(
            product=self.product,
            location=self.location,
            quantity_in=10,
            unit_cost=25.50,
            transaction_type="Receipt",
        )

        self.assertEqual(entry.unit_cost, 25.50)
        self.assertEqual(entry.total_cost, 255.0)  # 10 * 25.50

    async def test_ledger_transaction_types(self):
        """Test different transaction types."""
        StockLedger = get_model("StockLedger")

        types = ["Receipt", "Delivery", "Internal", "Adjustment", "Scrap", "Count"]

        for tx_type in types:
            entry = await StockLedger.create_entry(
                product=self.product,
                location=self.location,
                quantity_in=1,
                transaction_type=tx_type,
            )
            self.assertEqual(entry.transaction_type, tx_type)


class TestStockLedgerIntegration(TestCase):
    """Test StockLedger integration with other models."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")

        self.location = await Location.create(
            name="Stock",
            location_type="Storage",
        )

        self.product = await Product.create(
            name="Integration Test Product",
            track_inventory=True,
            tracking="None",
        )
        self.product_variant = await ProductVariant.filter(product=self.product).first()

        # Create initial quant
        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.location,
            quantity=100,
        )

    async def test_ledger_query_by_product(self):
        """Test querying ledger by product."""
        StockLedger = get_model("StockLedger")

        # Create multiple entries
        await StockLedger.create_entry(
            product=self.product,
            location=self.location,
            quantity_in=10,
            transaction_type="Receipt",
        )

        await StockLedger.create_entry(
            product=self.product,
            location=self.location,
            quantity_out=5,
            transaction_type="Delivery",
        )

        entries = await StockLedger.filter(product=self.product).all()
        self.assertEqual(len(entries), 2)

    async def test_ledger_query_by_location(self):
        """Test querying ledger by location."""
        StockLedger = get_model("StockLedger")
        Location = get_model("Location")

        other_location = await Location.create(
            name="Other Stock",
            location_type="Storage",
        )

        # Entry at main location
        await StockLedger.create_entry(
            product=self.product,
            location=self.location,
            quantity_in=10,
            transaction_type="Receipt",
        )

        # Entry at other location
        await StockLedger.create_entry(
            product=self.product,
            location=other_location,
            quantity_in=20,
            transaction_type="Receipt",
        )

        main_entries = await StockLedger.filter(location=self.location).all()
        other_entries = await StockLedger.filter(location=other_location).all()

        self.assertEqual(len(main_entries), 1)
        self.assertEqual(len(other_entries), 1)

    async def test_ledger_query_by_type(self):
        """Test querying ledger by transaction type."""
        StockLedger = get_model("StockLedger")

        await StockLedger.create_entry(
            product=self.product,
            location=self.location,
            quantity_in=10,
            transaction_type="Receipt",
        )

        await StockLedger.create_entry(
            product=self.product,
            location=self.location,
            quantity_out=5,
            transaction_type="Adjustment",
        )

        receipts = await StockLedger.filter(
            product=self.product, location=self.location, transaction_type="Receipt"
        ).all()
        adjustments = await StockLedger.filter(
            product=self.product, location=self.location, transaction_type="Adjustment"
        ).all()

        self.assertEqual(len(receipts), 1)
        self.assertEqual(len(adjustments), 1)
