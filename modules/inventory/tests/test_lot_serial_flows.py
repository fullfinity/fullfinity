"""
Tests for lot/serial tracking through complete transfer workflows.

Covers receipt with lot assignment, delivery with lot consumption,
serial uniqueness enforcement, multiple lots in one transfer,
FIFO reservation ordering for lot-tracked products, serial explosion,
lot_name generation/resolution, backorders with lots, and mixed products.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k "test_lot_serial"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from datetime import date, timedelta


class LotFlowTestBase(TestCase):
    """Base class with shared setup for lot/serial flow tests."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")

        self.company = await Company.create(name="Lot Flow Co")

        self.supplier_location = await Location.create(
            name="LF Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="LF Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="LF Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="LF Warehouse",
            code="LF-WH",
            company=self.company,
        )

        self.receipt_type = await TransferType.create(
            name="LF Receipts",
            code="LF-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
        )

        self.delivery_type = await TransferType.create(
            name="LF Deliveries",
            code="LF-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="Partial",
            create_backorder=True,
        )

    async def _generate_lot_names(self, transfer, overwrite=False):
        """Drive the LotGenerateWizard (current generation mechanism).

        Mirrors what the UI does: the Transfer button opens the wizard, the
        wizard pre-selects all tracked products and assigns names on confirm.
        Returns the number of lines that received a generated lot_name.
        """
        LotGenerateWizard = get_model("LotGenerateWizard")
        TransferLine = get_model("TransferLine")

        await transfer.fetch_related("lines")
        product_ids, seen = [], set()
        for line in transfer.lines or []:
            await line.fetch_related("product_variant")
            await line.product_variant.fetch_related("product")
            p = line.product_variant.product
            if p and p.tracking in ("Lot", "Serial") and p.id not in seen:
                product_ids.append(p.id)
                seen.add(p.id)

        # Count lines that already have a lot_name before generation so callers
        # can assert how many new names were assigned.
        before = [l.id for l in await TransferLine.filter(transfer=transfer).all() if l.lot_name]

        if not product_ids:
            # Nothing tracked to generate — wizard would reject an empty selection.
            return 0

        # LotGenerateWizard is transient (no DB table), so build it in-memory the
        # same way the framework instantiates a wizard from a form, then drive its
        # generation action. This is the current production mechanism.
        wizard = await LotGenerateWizard.new(
            {
                "transfer": transfer.id,
                "products": product_ids,
                "overwrite": overwrite,
            },
            init_mode=False,
        )
        await wizard.action_generate()

        after = [l for l in await TransferLine.filter(transfer=transfer).all() if l.lot_name]
        return len([l for l in after if l.id not in before])

    async def _receive_with_lot(self, variant, qty, lot):
        """Helper: create receipt, confirm, set done_qty with lot, validate."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=variant,
            quantity=qty,
        )
        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(done_qty=qty, lot=lot)
        await transfer.action_validate()
        return transfer


class TestLotReceipt(LotFlowTestBase):
    """Test receipt with lot tracking creates correct stock levels."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")

        self.product = await Product.create(
            name="Lot Receipt Product",
            product_type="Storable",
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.lot_a = await Lot.create(
            name="LOT-RECV-A",
            product=self.product,
            lot_type="Lot",
        )
        self.lot_b = await Lot.create(
            name="LOT-RECV-B",
            product=self.product,
            lot_type="Lot",
        )

    async def test_receive_with_lot_creates_stock_by_lot(self):
        """Receipt with lot → stock level has lot reference."""
        StockLevel = get_model("StockLevel")

        await self._receive_with_lot(self.variant, 50, self.lot_a)

        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot_a,
        ).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 50.0, places=2)

    async def test_receive_multiple_lots_in_separate_transfers(self):
        """Two receipts with different lots → two stock levels."""
        StockLevel = get_model("StockLevel")

        await self._receive_with_lot(self.variant, 30, self.lot_a)
        await self._receive_with_lot(self.variant, 20, self.lot_b)

        stock_a = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot_a,
        ).first()
        stock_b = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot_b,
        ).first()

        self.assertIsNotNone(stock_a)
        self.assertIsNotNone(stock_b)
        self.assertAlmostEqual(stock_a.quantity, 30.0, places=2)
        self.assertAlmostEqual(stock_b.quantity, 20.0, places=2)

    async def test_lot_required_on_receipt_for_tracked_product(self):
        """Missing lot on tracked product raises error on validate."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=10,
            # No lot specified
        )
        await transfer.action_confirm()

        # Setting done_qty without a lot on a tracked product is rejected at the
        # update() itself — the lot-tracking constraint runs on every write path.
        line = await TransferLine.filter(transfer=transfer).first()
        with self.assertRaises(Exception):
            await line.update(done_qty=10)


class TestLotDelivery(LotFlowTestBase):
    """Test delivery with lot tracking reduces correct lot stock."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        self.product = await Product.create(
            name="Lot Delivery Product",
            product_type="Storable",
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.lot_a = await Lot.create(
            name="LOT-DEL-A",
            product=self.product,
            lot_type="Lot",
        )
        self.lot_b = await Lot.create(
            name="LOT-DEL-B",
            product=self.product,
            lot_type="Lot",
        )

        # Pre-stock: LOT-A = 50, LOT-B = 30
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=50,
            lot=self.lot_a,
        )
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=30,
            lot=self.lot_b,
        )

    async def test_deliver_with_lot_reduces_lot_stock(self):
        """Stock 50 in LOT-A, deliver 20 → LOT-A stock = 30."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=20,
            lot=self.lot_a,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

        stock_a = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot_a,
        ).first()
        self.assertIsNotNone(stock_a)
        self.assertAlmostEqual(stock_a.quantity, 30.0, places=2)

        # LOT-B should be untouched
        stock_b = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot_b,
        ).first()
        self.assertIsNotNone(stock_b)
        self.assertAlmostEqual(stock_b.quantity, 30.0, places=2)


class TestSerialReceipt(LotFlowTestBase):
    """Test serial-tracked product receipt flows."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")

        self.product = await Product.create(
            name="Serial Receipt Product",
            product_type="Storable",
            tracking="Serial",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.serial1 = await Lot.create(
            name="SN-RECV-001",
            product=self.product,
            lot_type="Serial",
        )
        self.serial2 = await Lot.create(
            name="SN-RECV-002",
            product=self.product,
            lot_type="Serial",
        )
        self.serial3 = await Lot.create(
            name="SN-RECV-003",
            product=self.product,
            lot_type="Serial",
        )

    async def test_serial_receipt_qty_must_be_one(self):
        """Serial product with done_qty > 1 raises error on validate."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=5,
            lot=self.serial1,
        )
        await transfer.action_confirm()

        # Serial lines must have qty 1 — done_qty=5 is rejected at the update()
        # itself (the constraint runs on every write path).
        line = await TransferLine.filter(transfer=transfer).first()
        with self.assertRaises(Exception):
            await line.update(done_qty=5)

    async def test_receive_single_serial(self):
        """Receive one serial number with qty=1 → stock level = 1."""
        StockLevel = get_model("StockLevel")

        await self._receive_with_lot(self.variant, 1, self.serial1)

        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.serial1,
        ).first()
        self.assertIsNotNone(stock)
        self.assertEqual(stock.quantity, 1)


class TestSerialDelivery(LotFlowTestBase):
    """Test serial-tracked product delivery flows."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        self.product = await Product.create(
            name="Serial Delivery Product",
            product_type="Storable",
            tracking="Serial",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.serial1 = await Lot.create(
            name="SN-DEL-001",
            product=self.product,
            lot_type="Serial",
        )
        self.serial2 = await Lot.create(
            name="SN-DEL-002",
            product=self.product,
            lot_type="Serial",
        )

        # Pre-stock serials
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=1,
            lot=self.serial1,
        )
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=1,
            lot=self.serial2,
        )

    async def test_serial_delivery_qty_one(self):
        """Serial product delivery with qty=1 succeeds and removes stock."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=1,
            lot=self.serial1,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=1)
        await transfer.action_validate()

        # Serial1 stock should be 0
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.serial1,
        ).first()
        self.assertTrue(stock is None or stock.quantity == 0)

        # Serial2 stock should still be 1
        stock2 = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.serial2,
        ).first()
        self.assertIsNotNone(stock2)
        self.assertEqual(stock2.quantity, 1)


class TestLotQtyOnHand(LotFlowTestBase):
    """Test lot.qty_on_hand computed field."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        self.product = await Product.create(
            name="Lot QOH Product",
            product_type="Storable",
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.lot = await Lot.create(
            name="LOT-QOH",
            product=self.product,
            lot_type="Lot",
        )

        # Pre-stock 75 units in this lot
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=75,
            lot=self.lot,
        )

    async def test_lot_qty_on_hand_matches_stock_levels(self):
        """lot.qty_on_hand matches sum of stock levels for that lot."""
        Lot = get_model("Lot")

        lot = await Lot.filter(id=self.lot.id).first()
        await lot.compute_qty_on_hand()
        self.assertAlmostEqual(lot.qty_on_hand, 75.0, places=2)

    async def test_lot_qty_on_hand_after_delivery(self):
        """After delivering 25 from lot, qty_on_hand = 50."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=25,
            lot=self.lot,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

        lot = await Lot.filter(id=self.lot.id).first()
        await lot.compute_qty_on_hand()
        self.assertAlmostEqual(lot.qty_on_hand, 50.0, places=2)


# =============================================================================
# Serial Explosion Tests
# =============================================================================


class TestSerialExplosion(LotFlowTestBase):
    """Test that serial-tracked products explode plan qty N into N lines of qty 1."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.serial_product = await Product.create(
            name="Serial Explosion Product",
            product_type="Storable",
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.lot_product = await Product.create(
            name="Lot Explosion Product",
            product_type="Storable",
            tracking="Lot",
        )
        self.lot_variant = await ProductVariant.filter(product=self.lot_product).first()

        self.untracked_product = await Product.create(
            name="Untracked Product",
            product_type="Storable",
            tracking="None",
        )
        self.untracked_variant = await ProductVariant.filter(product=self.untracked_product).first()

    async def test_serial_receipt_explodes_to_n_lines(self):
        """Receipt plan for serial product qty=5 → 5 TransferLines, each with planned_qty=1."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=5,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 5)
        for line in lines:
            self.assertAlmostEqual(line.planned_qty, 1.0, places=2)

    async def test_serial_receipt_10_units_creates_10_lines(self):
        """Receipt plan qty=10 for serial product → exactly 10 lines."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=10,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 10)
        total_planned = sum(line.planned_qty for line in lines)
        self.assertAlmostEqual(total_planned, 10.0, places=2)

    async def test_lot_product_does_not_explode(self):
        """Lot-tracked product qty=5 → 1 TransferLine with planned_qty=5."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=5,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 1)
        self.assertAlmostEqual(lines[0].planned_qty, 5.0, places=2)

    async def test_untracked_product_does_not_explode(self):
        """Non-tracked product qty=10 → 1 TransferLine with planned_qty=10."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.untracked_variant,
            quantity=10,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 1)
        self.assertAlmostEqual(lines[0].planned_qty, 10.0, places=2)

    async def test_serial_explosion_no_reservation_policy(self):
        """Serial explosion works with reservation_policy='None' too."""
        TransferType = get_model("TransferType")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        no_reserve_receipt = await TransferType.create(
            name="No Reserve Receipt",
            code="NR-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
            reservation_policy="None",
        )

        transfer = await Transfer.create(
            transfer_type=no_reserve_receipt,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=7,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 7)
        for line in lines:
            self.assertAlmostEqual(line.planned_qty, 1.0, places=2)

    async def test_serial_explosion_lines_all_link_to_plan(self):
        """All exploded lines reference the original TransferPlan."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        plan = await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=3,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 3)
        for line in lines:
            await line.fetch_related("transfer_plan")
            self.assertEqual(line.transfer_plan.id, plan.id)


# =============================================================================
# Generate Lot/Serial Names Tests
# =============================================================================


class TestGenerateLotNames(LotFlowTestBase):
    """Test action_generate_lot_names on Transfer."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.serial_product = await Product.create(
            name="Gen Serial Product",
            product_type="Storable",
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.lot_product = await Product.create(
            name="Gen Lot Product",
            product_type="Storable",
            tracking="Lot",
        )
        self.lot_variant = await ProductVariant.filter(product=self.lot_product).first()

        self.no_track_product = await Product.create(
            name="Gen NoTrack Product",
            product_type="Storable",
            tracking="None",
        )
        self.no_track_variant = await ProductVariant.filter(product=self.no_track_product).first()

    async def _create_confirmed_receipt(self, plans):
        """Helper: create receipt with multiple plan lines and confirm it.

        Args:
            plans: list of (variant, qty) tuples
        Returns:
            Transfer instance (confirmed)
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        for variant, qty in plans:
            await TransferPlan.create(
                transfer=transfer,
                product_variant=variant,
                quantity=qty,
            )
        await transfer.action_confirm()
        return transfer

    async def test_generate_serial_names_unique_per_line(self):
        """Each serial line gets a unique SN/XXXXX name."""
        TransferLine = get_model("TransferLine")

        transfer = await self._create_confirmed_receipt([(self.serial_variant, 3)])
        await self._generate_lot_names(transfer)

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 3)

        lot_names = [line.lot_name for line in lines]
        # All should be set
        for name in lot_names:
            self.assertIsNotNone(name)
            self.assertTrue(name.startswith("SN/"))
        # All should be unique
        self.assertEqual(len(set(lot_names)), 3)

    async def test_generate_lot_names_shared_per_product(self):
        """All lot-tracked lines for the same product share one LOT/XXXXX name."""
        TransferLine = get_model("TransferLine")

        # Create receipt with 2 plan lines for the same lot product
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=10,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=20,
        )
        await transfer.action_confirm()

        await self._generate_lot_names(transfer)

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 2)

        lot_names = [line.lot_name for line in lines]
        for name in lot_names:
            self.assertIsNotNone(name)
            self.assertTrue(name.startswith("LOT/"))
        # Both lines should share the same lot name
        self.assertEqual(lot_names[0], lot_names[1])

    async def test_generate_skips_lines_with_existing_lot(self):
        """Lines that already have a lot M2O are not overwritten."""
        Lot = get_model("Lot")
        TransferLine = get_model("TransferLine")

        transfer = await self._create_confirmed_receipt([(self.serial_variant, 3)])

        # Manually assign a lot to the first line
        existing_lot = await Lot.create(
            name="VENDOR-SN-001",
            product=self.serial_product,
            lot_type="Serial",
        )
        lines = await TransferLine.filter(transfer=transfer).all()
        await lines[0].update(lot=existing_lot)

        await self._generate_lot_names(transfer)

        lines = await TransferLine.filter(transfer=transfer).order_by("id ASC").all()
        # First line should keep its existing lot, no lot_name set
        await lines[0].fetch_related("lot")
        self.assertEqual(lines[0].lot.id, existing_lot.id)
        # Other 2 lines should have generated lot_names
        self.assertIsNotNone(lines[1].lot_name)
        self.assertIsNotNone(lines[2].lot_name)

    async def test_generate_skips_lines_with_existing_lot_name(self):
        """Lines that already have a lot_name text are not overwritten."""
        TransferLine = get_model("TransferLine")

        transfer = await self._create_confirmed_receipt([(self.serial_variant, 3)])

        lines = await TransferLine.filter(transfer=transfer).all()
        await lines[0].update(lot_name="MANUAL-SN-001")

        await self._generate_lot_names(transfer)

        lines = await TransferLine.filter(transfer=transfer).order_by("id ASC").all()
        # First line should keep its manual name
        self.assertEqual(lines[0].lot_name, "MANUAL-SN-001")
        # Other lines should have generated names
        self.assertTrue(lines[1].lot_name.startswith("SN/"))
        self.assertTrue(lines[2].lot_name.startswith("SN/"))

    async def test_generate_skips_untracked_products(self):
        """Non-tracked product lines are not assigned lot_names."""
        TransferLine = get_model("TransferLine")

        transfer = await self._create_confirmed_receipt([(self.no_track_variant, 5)])
        await self._generate_lot_names(transfer)

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 1)
        self.assertFalse(bool(lines[0].lot_name))

    async def test_generate_is_noop_when_all_assigned(self):
        """When all lines already have names, generation assigns nothing and
        leaves the existing names untouched."""
        TransferLine = get_model("TransferLine")

        transfer = await self._create_confirmed_receipt([(self.serial_variant, 2)])

        # Pre-assign lot_name to all lines
        lines = await TransferLine.filter(transfer=transfer).order_by("id ASC").all()
        for i, line in enumerate(lines):
            await line.update(lot_name=f"EXISTING-{i}")

        # Generation should be a no-op: no new names assigned (overwrite=False).
        generated = await self._generate_lot_names(transfer)
        self.assertEqual(generated, 0)

        lines = await TransferLine.filter(transfer=transfer).order_by("id ASC").all()
        for i, line in enumerate(lines):
            self.assertEqual(line.lot_name, f"EXISTING-{i}")

    async def test_generate_rejects_draft_state(self):
        """action_generate_lot_names raises error on Draft transfers."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=3,
        )
        # Do NOT confirm — still in Draft

        with self.assertRaises(Exception):
            await transfer.action_generate_lot_names()

    async def test_generate_mixed_serial_and_lot_products(self):
        """Transfer with both serial and lot products generates correct names."""
        TransferLine = get_model("TransferLine")

        transfer = await self._create_confirmed_receipt(
            [
                (self.serial_variant, 3),
                (self.lot_variant, 10),
            ]
        )
        await self._generate_lot_names(transfer)

        lines = await TransferLine.filter(transfer=transfer).order_by("id ASC").all()
        # 3 serial lines + 1 lot line = 4 lines total
        self.assertEqual(len(lines), 4)

        serial_lines = [l for l in lines if l.lot_name and l.lot_name.startswith("SN/")]
        lot_lines = [l for l in lines if l.lot_name and l.lot_name.startswith("LOT/")]

        self.assertEqual(len(serial_lines), 3)
        self.assertEqual(len(lot_lines), 1)

        # Serial names should all be unique
        serial_names = [l.lot_name for l in serial_lines]
        self.assertEqual(len(set(serial_names)), 3)

    async def test_generate_serial_names_are_sequential(self):
        """Generated serial names follow sequence order (incrementing numbers)."""
        TransferLine = get_model("TransferLine")

        transfer = await self._create_confirmed_receipt([(self.serial_variant, 3)])
        await self._generate_lot_names(transfer)

        lines = await TransferLine.filter(transfer=transfer).order_by("id ASC").all()
        names = [line.lot_name for line in lines]

        # Extract numeric parts and verify they're sequential
        numbers = [int(n.split("/")[-1]) for n in names]
        for i in range(1, len(numbers)):
            self.assertEqual(numbers[i], numbers[i - 1] + 1)


# =============================================================================
# Resolve Lot Names Tests
# =============================================================================


class TestResolveLotNames(LotFlowTestBase):
    """Test _resolve_lot_names (called during action_validate)."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.serial_product = await Product.create(
            name="Resolve Serial Product",
            product_type="Storable",
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.lot_product = await Product.create(
            name="Resolve Lot Product",
            product_type="Storable",
            tracking="Lot",
        )
        self.lot_variant = await ProductVariant.filter(product=self.lot_product).first()

    async def test_lot_name_resolved_to_lot_record_on_validate(self):
        """lot_name text creates a Lot record and populates line.lot on validate."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=10,
        )
        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(lot_name="TEST-LOT-001", done_qty=10)

        await transfer.action_validate()

        # Re-fetch line to get updated lot
        line = await TransferLine.filter(id=line.id).first()
        await line.fetch_related("lot")
        self.assertIsNotNone(line.lot)
        self.assertEqual(line.lot.name, "TEST-LOT-001")

        # Lot record should exist in DB
        lot = await Lot.filter(name="TEST-LOT-001", product=self.lot_product).first()
        self.assertIsNotNone(lot)
        self.assertEqual(lot.lot_type, "Lot")

    async def test_serial_lot_name_creates_serial_lot_record(self):
        """Serial lot_name creates Lot with lot_type='Serial'."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=1,
        )
        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(lot_name="SN-RESOLVE-001", done_qty=1)

        await transfer.action_validate()

        lot = await Lot.filter(name="SN-RESOLVE-001", product=self.serial_product).first()
        self.assertIsNotNone(lot)
        self.assertEqual(lot.lot_type, "Serial")

    async def test_lot_name_reuses_existing_lot_record(self):
        """If a Lot record with matching name+product already exists, it is reused."""
        Lot = get_model("Lot")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        existing_lot = await Lot.create(
            name="PRE-EXISTING-LOT",
            product=self.lot_product,
            lot_type="Lot",
        )

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=5,
        )
        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(lot_name="PRE-EXISTING-LOT", done_qty=5)

        await transfer.action_validate()

        line = await TransferLine.filter(id=line.id).first()
        await line.fetch_related("lot")
        self.assertEqual(line.lot.id, existing_lot.id)

        # No duplicate lot should be created
        count = await Lot.filter(name="PRE-EXISTING-LOT", product=self.lot_product).count()
        self.assertEqual(count, 1)

    async def test_lot_name_not_resolved_when_done_qty_zero(self):
        """Lines with done_qty=0 are skipped during resolution."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=5,
        )
        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(lot_name="ZERO-QTY-LOT", done_qty=0)

        # Validate with 0 done should either skip or create backorder
        # The lot_name should NOT be resolved to a Lot record
        # We need at least some done_qty for validation to proceed
        # Let's just check _resolve_lot_names doesn't create the lot
        await transfer.fetch_related("lines", "transfer_type", "warehouse")
        await transfer._resolve_lot_names()

        lot = await Lot.filter(name="ZERO-QTY-LOT").first()
        self.assertIsNone(lot)

    async def test_lot_name_skipped_when_lot_already_set(self):
        """Lines with lot M2O already set skip lot_name resolution."""
        Lot = get_model("Lot")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        existing_lot = await Lot.create(
            name="ALREADY-SET-LOT",
            product=self.lot_product,
            lot_type="Lot",
        )

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=5,
        )
        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(lot=existing_lot, lot_name="SHOULD-BE-IGNORED", done_qty=5)

        await transfer.action_validate()

        line = await TransferLine.filter(id=line.id).first()
        await line.fetch_related("lot")
        # Should keep the original lot, not create from lot_name
        self.assertEqual(line.lot.id, existing_lot.id)

    async def test_full_generate_and_resolve_flow(self):
        """End-to-end: generate lot names → set done_qty → validate → lots created."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=3,
        )
        await transfer.action_confirm()

        # Step 1: Generate names
        await self._generate_lot_names(transfer)

        lines = await TransferLine.filter(transfer=transfer).order_by("id ASC").all()
        self.assertEqual(len(lines), 3)
        generated_names = [line.lot_name for line in lines]
        for name in generated_names:
            self.assertTrue(name.startswith("SN/"))

        # Step 2: Set done_qty on all lines
        for line in lines:
            await line.update(done_qty=1)

        # Step 3: Validate → lot_names resolved to Lot records
        await transfer.action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

        # Verify Lot records were created
        for name in generated_names:
            lot = await Lot.filter(name=name, product=self.serial_product).first()
            self.assertIsNotNone(lot, f"Lot record for '{name}' should exist")
            self.assertEqual(lot.lot_type, "Serial")

        # Verify stock levels were created with lot references
        for name in generated_names:
            lot = await Lot.filter(name=name).first()
            stock = await StockLevel.filter(
                product_variant=self.serial_variant,
                location=self.stock_location,
                lot=lot,
            ).first()
            self.assertIsNotNone(stock, f"Stock level for lot '{name}' should exist")
            self.assertAlmostEqual(stock.quantity, 1.0, places=2)


# =============================================================================
# Lot_name Validation Tests
# =============================================================================


class TestLotNameValidation(LotFlowTestBase):
    """Test validate_lot_tracking accepts lot_name as valid lot assignment."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.serial_product = await Product.create(
            name="LotNameVal Serial",
            product_type="Storable",
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.lot_product = await Product.create(
            name="LotNameVal Lot",
            product_type="Storable",
            tracking="Lot",
        )
        self.lot_variant = await ProductVariant.filter(product=self.lot_product).first()

    async def test_lot_name_satisfies_lot_tracking_requirement(self):
        """Lot-tracked product with lot_name (no lot M2O) passes validation."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=5,
        )
        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(lot_name="VENDOR-LOT-123", done_qty=5)

        # Should not raise
        await transfer.action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

    async def test_lot_name_satisfies_serial_tracking_requirement(self):
        """Serial-tracked product with lot_name and done_qty=1 passes validation."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=1,
        )
        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(lot_name="VENDOR-SN-001", done_qty=1)

        # Should not raise
        await transfer.action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

    async def test_neither_lot_nor_lot_name_raises_for_tracked_product(self):
        """Lot-tracked product with no lot and no lot_name raises on validate."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=5,
        )
        await transfer.action_confirm()

        # No lot, no lot_name on a tracked product — rejected at the update()
        # itself (the constraint runs on every write path).
        line = await TransferLine.filter(transfer=transfer).first()
        with self.assertRaises(Exception):
            await line.update(done_qty=5)


# =============================================================================
# Duplicate Lot/Serial Name Tests
# =============================================================================


class TestLotUniqueTogether(LotFlowTestBase):
    """Test _unique_together = [('name', 'product')] on Lot model."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.product_a = await Product.create(
            name="UniqLot Product A",
            product_type="Storable",
            tracking="Lot",
        )
        self.variant_a = await ProductVariant.filter(product=self.product_a).first()

        self.product_b = await Product.create(
            name="UniqLot Product B",
            product_type="Storable",
            tracking="Lot",
        )
        self.variant_b = await ProductVariant.filter(product=self.product_b).first()

    async def test_duplicate_lot_name_same_product_raises(self):
        """Creating two lots with the same name for the same product raises error."""
        Lot = get_model("Lot")

        await Lot.create(
            name="DUPLICATE-LOT",
            product=self.product_a,
            lot_type="Lot",
        )
        with self.assertRaises(Exception):
            await Lot.create(
                name="DUPLICATE-LOT",
                product=self.product_a,
                lot_type="Lot",
            )

    async def test_same_lot_name_different_products_allowed(self):
        """Same lot name for different products is allowed."""
        Lot = get_model("Lot")

        lot_a = await Lot.create(
            name="SHARED-LOT-NAME",
            product=self.product_a,
            lot_type="Lot",
        )
        lot_b = await Lot.create(
            name="SHARED-LOT-NAME",
            product=self.product_b,
            lot_type="Lot",
        )

        self.assertIsNotNone(lot_a.id)
        self.assertIsNotNone(lot_b.id)
        self.assertNotEqual(lot_a.id, lot_b.id)

    async def test_get_or_create_reuses_lot_for_same_name_product(self):
        """Lot.get_or_create with same (name, product) returns existing lot."""
        Lot = get_model("Lot")

        original = await Lot.create(
            name="GET-OR-CREATE-LOT",
            product=self.product_a,
            lot_type="Lot",
        )
        found, created = await Lot.get_or_create(
            name="GET-OR-CREATE-LOT",
            product=self.product_a,
            defaults={"lot_type": "Lot"},
        )
        self.assertFalse(created)
        self.assertEqual(found.id, original.id)


# =============================================================================
# Mixed Products on One Transfer Tests
# =============================================================================


class TestMixedProductTransfer(LotFlowTestBase):
    """Test transfers with a mix of serial, lot, and untracked products."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.serial_product = await Product.create(
            name="Mixed Serial Product",
            product_type="Storable",
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.lot_product = await Product.create(
            name="Mixed Lot Product",
            product_type="Storable",
            tracking="Lot",
        )
        self.lot_variant = await ProductVariant.filter(product=self.lot_product).first()

        self.plain_product = await Product.create(
            name="Mixed Plain Product",
            product_type="Storable",
            tracking="None",
        )
        self.plain_variant = await ProductVariant.filter(product=self.plain_product).first()

    async def test_mixed_receipt_correct_line_counts(self):
        """Receipt with serial(3) + lot(10) + plain(5) → 3+1+1=5 lines."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=3,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=10,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.plain_variant,
            quantity=5,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        # Serial: 3 lines (qty 1 each), Lot: 1 line (qty 10), Plain: 1 line (qty 5)
        self.assertEqual(len(lines), 5)

        # Count by product variant
        serial_lines = [
            l
            for l in lines
            if l.product_variant.id == self.serial_variant.id
            or (hasattr(l, "_data") and l._data.get("product_variant") == self.serial_variant.id)
        ]
        # Simpler: check planned_qty pattern
        qty_one_lines = [l for l in lines if l.planned_qty == 1.0]
        self.assertEqual(len(qty_one_lines), 3)  # 3 serial lines

    async def test_mixed_receipt_generate_and_validate(self):
        """Full flow: mixed products → generate lot names → validate → correct stock."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=2,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=10,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.plain_variant,
            quantity=5,
        )
        await transfer.action_confirm()

        # Generate lot names (only affects serial and lot lines)
        await self._generate_lot_names(transfer)

        # Set done_qty on all lines
        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)

        # Validate
        await transfer.action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

        # Plain product stock
        plain_stock = await StockLevel.filter(
            product_variant=self.plain_variant,
            location=self.stock_location,
        ).first()
        self.assertIsNotNone(plain_stock)
        self.assertAlmostEqual(plain_stock.quantity, 5.0, places=2)

        # Lot product stock (should have a lot reference)
        lot_stocks = await StockLevel.filter(
            product_variant=self.lot_variant,
            location=self.stock_location,
        ).all()
        total_lot_qty = sum(s.quantity for s in lot_stocks)
        self.assertAlmostEqual(total_lot_qty, 10.0, places=2)

        # Serial product stock (2 separate stock levels, each qty=1)
        serial_stocks = await StockLevel.filter(
            product_variant=self.serial_variant,
            location=self.stock_location,
        ).all()
        total_serial_qty = sum(s.quantity for s in serial_stocks)
        self.assertAlmostEqual(total_serial_qty, 2.0, places=2)


# =============================================================================
# Partial Receipt + Backorder with Serial Products
# =============================================================================


class TestSerialBackorder(LotFlowTestBase):
    """Test partial receipt of serial-tracked products creates correct backorder."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        TransferType = get_model("TransferType")

        self.serial_product = await Product.create(
            name="Serial BO Product",
            product_type="Storable",
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        # Receipt type with backorders enabled
        self.bo_receipt_type = await TransferType.create(
            name="Serial BO Receipts",
            code="SBO-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
            create_backorder=True,
        )

    async def test_partial_serial_receipt_creates_backorder(self):
        """Receive 3 of 5 serials → backorder for remaining 2."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.bo_receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=5,
        )
        await transfer.action_confirm()

        # Should have 5 lines
        lines = await TransferLine.filter(transfer=transfer).order_by("id ASC").all()
        self.assertEqual(len(lines), 5)

        # Generate lot names for all
        await self._generate_lot_names(transfer)

        # Only process 3 of 5 lines
        lines = await TransferLine.filter(transfer=transfer).order_by("id ASC").all()
        for line in lines[:3]:
            await line.update(done_qty=1)
        # Lines 4,5 remain done_qty=0

        await transfer.action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

        # Backorder should exist with remaining 2
        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)

        bo_plans = await TransferPlan.filter(transfer=backorder).all()
        total_bo_qty = sum(p.quantity for p in bo_plans)
        self.assertAlmostEqual(total_bo_qty, 2.0, places=2)

    async def test_serial_backorder_explodes_correctly(self):
        """Backorder for serial product also creates qty=1 lines."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.bo_receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=4,
        )
        await transfer.action_confirm()

        await self._generate_lot_names(transfer)

        # Process 2 of 4
        lines = await TransferLine.filter(transfer=transfer).order_by("id ASC").all()
        for line in lines[:2]:
            await line.update(done_qty=1)

        await transfer.action_validate()

        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)

        # Backorder should have exploded into qty=1 lines
        bo_lines = await TransferLine.filter(transfer=backorder).all()
        self.assertEqual(len(bo_lines), 2)
        for line in bo_lines:
            self.assertAlmostEqual(line.planned_qty, 1.0, places=2)

    async def test_serial_backorder_validate_completes_total_stock(self):
        """Receive 2/4, then receive remaining 2 from backorder → total stock = 4."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        transfer = await Transfer.create(
            transfer_type=self.bo_receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=4,
        )
        await transfer.action_confirm()
        await self._generate_lot_names(transfer)

        # Receive first 2
        lines = await TransferLine.filter(transfer=transfer).order_by("id ASC").all()
        for line in lines[:2]:
            await line.update(done_qty=1)
        await transfer.action_validate()

        # Find backorder and process it
        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)

        await self._generate_lot_names(backorder)
        bo_lines = await TransferLine.filter(transfer=backorder).all()
        for line in bo_lines:
            await line.update(done_qty=1)
        await backorder.action_validate()

        # Total serial stock should be 4
        serial_stocks = await StockLevel.filter(
            product_variant=self.serial_variant,
            location=self.stock_location,
        ).all()
        total_qty = sum(s.quantity for s in serial_stocks)
        self.assertAlmostEqual(total_qty, 4.0, places=2)


# =============================================================================
# Backorder with Lot-Tracked Products
# =============================================================================


class TestLotBackorder(LotFlowTestBase):
    """Test partial receipt of lot-tracked products with backorders."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        TransferType = get_model("TransferType")

        self.lot_product = await Product.create(
            name="Lot BO Product",
            product_type="Storable",
            tracking="Lot",
        )
        self.lot_variant = await ProductVariant.filter(product=self.lot_product).first()

        self.bo_receipt_type = await TransferType.create(
            name="Lot BO Receipts",
            code="LBO-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
            create_backorder=True,
        )

    async def test_partial_lot_receipt_backorder(self):
        """Receive 6 of 10 with lot → backorder for remaining 4."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.bo_receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=10,
        )
        await transfer.action_confirm()
        await self._generate_lot_names(transfer)

        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(done_qty=6)

        await transfer.action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)

        bo_plans = await TransferPlan.filter(transfer=backorder).all()
        total_bo_qty = sum(p.quantity for p in bo_plans)
        self.assertAlmostEqual(total_bo_qty, 4.0, places=2)

    async def test_lot_receipt_backorder_full_stock(self):
        """Receive 6/10 + backorder 4/4 → total stock = 10."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        transfer = await Transfer.create(
            transfer_type=self.bo_receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=10,
        )
        await transfer.action_confirm()
        await self._generate_lot_names(transfer)

        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(done_qty=6)
        await transfer.action_validate()

        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)
        await self._generate_lot_names(backorder)

        bo_lines = await TransferLine.filter(transfer=backorder).all()
        for boline in bo_lines:
            await boline.update(done_qty=boline.planned_qty)
        await backorder.action_validate()

        # Total lot stock = 10
        lot_stocks = await StockLevel.filter(
            product_variant=self.lot_variant,
            location=self.stock_location,
        ).all()
        total_qty = sum(s.quantity for s in lot_stocks)
        self.assertAlmostEqual(total_qty, 10.0, places=2)


# =============================================================================
# Delivery with Lot Selection (DataCombo path, not lot_name)
# =============================================================================


class TestDeliveryLotSelection(LotFlowTestBase):
    """Test that deliveries use lot M2O (DataCombo) not lot_name."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        self.serial_product = await Product.create(
            name="Delivery Lot Select Product",
            product_type="Storable",
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        # Pre-stock 3 serials
        self.serials = []
        for i in range(3):
            lot = await Lot.create(
                name=f"SN-DELSEL-{i:03d}",
                product=self.serial_product,
                lot_type="Serial",
            )
            self.serials.append(lot)
            await StockLevel.update_quantity(
                product_variant=self.serial_variant,
                location=self.stock_location,
                quantity_change=1,
                lot=lot,
            )

    async def test_delivery_serial_with_lot_m2o(self):
        """Outbound delivery with lot M2O set correctly reduces stock."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=1,
            lot=self.serials[0],
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=1)
        await transfer.action_validate()

        # Serial 0 should have 0 stock, serials 1,2 should still have 1
        stock0 = await StockLevel.filter(
            product_variant=self.serial_variant,
            location=self.stock_location,
            lot=self.serials[0],
        ).first()
        self.assertTrue(stock0 is None or stock0.quantity == 0)

        stock1 = await StockLevel.filter(
            product_variant=self.serial_variant,
            location=self.stock_location,
            lot=self.serials[1],
        ).first()
        self.assertIsNotNone(stock1)
        self.assertEqual(stock1.quantity, 1)

    async def test_generate_lot_names_not_needed_for_delivery(self):
        """Generation is a no-op for a delivery whose lines already carry a lot
        (set from reservation): lines with a linked Lot are never generated."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=1,
            lot=self.serials[0],
        )
        await transfer.action_confirm()

        # Lines already have lot set from reservation, so nothing is generated.
        generated = await self._generate_lot_names(transfer)
        self.assertEqual(generated, 0)

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            self.assertFalse(bool(line.lot_name))


# =============================================================================
# Edge Cases and Negative Tests
# =============================================================================


class TestLotSerialEdgeCases(LotFlowTestBase):
    """Edge cases and negative tests for lot/serial flows."""

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.serial_product = await Product.create(
            name="Edge Serial Product",
            product_type="Storable",
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.lot_product = await Product.create(
            name="Edge Lot Product",
            product_type="Storable",
            tracking="Lot",
        )
        self.lot_variant = await ProductVariant.filter(product=self.lot_product).first()

    async def test_serial_done_qty_greater_than_one_rejected(self):
        """Serial line with done_qty=2 raises validation error on create."""
        TransferLine = get_model("TransferLine")
        Transfer = get_model("Transfer")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )

        # TransferLine.create() runs @Model.validate constraints
        # validate_quantities: done_qty > planned_qty raises UserError
        with self.assertRaises(Exception):
            await TransferLine.create(
                transfer=transfer,
                product_variant=self.serial_variant,
                planned_qty=1,
                done_qty=2,
            )

    async def test_lot_mismatch_product_rejected(self):
        """Lot belonging to product A on a line for product B raises error on create."""
        Lot = get_model("Lot")
        TransferLine = get_model("TransferLine")
        Transfer = get_model("Transfer")

        wrong_lot = await Lot.create(
            name="WRONG-PRODUCT-LOT",
            product=self.lot_product,
            lot_type="Lot",
        )

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )

        # TransferLine.create() runs @Model.validate constraints
        # validate_lot_product_match: lot product != line product raises UserError
        with self.assertRaises(Exception):
            await TransferLine.create(
                transfer=transfer,
                product_variant=self.serial_variant,  # Serial product
                planned_qty=1,
                lot=wrong_lot,  # Lot belongs to lot_product, not serial_product
            )

    async def test_zero_quantity_plan_raises_on_confirm(self):
        """Transfer with plan qty=0 raises error on confirm."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=0,
        )

        with self.assertRaises(Exception):
            await transfer.action_confirm()

    async def test_negative_planned_qty_rejected(self):
        """TransferLine with negative planned_qty raises validation error."""
        TransferLine = get_model("TransferLine")
        Transfer = get_model("Transfer")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )

        with self.assertRaises(Exception):
            await TransferLine.create(
                transfer=transfer,
                product_variant=self.serial_variant,
                planned_qty=-5,
            )

    async def test_negative_done_qty_rejected(self):
        """TransferLine with negative done_qty raises validation error on create."""
        TransferLine = get_model("TransferLine")
        Transfer = get_model("Transfer")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )

        # TransferLine.create() runs @Model.validate constraints
        # validate_quantities: done_qty < 0 raises UserError
        with self.assertRaises(Exception):
            await TransferLine.create(
                transfer=transfer,
                product_variant=self.serial_variant,
                planned_qty=1,
                done_qty=-1,
            )

    async def test_validate_done_transfer_raises(self):
        """Cannot validate a transfer that is already Done."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")

        lot = await Lot.create(
            name="DONE-LOT",
            product=self.lot_product,
            lot_type="Lot",
        )

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=5,
            lot=lot,
        )
        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(done_qty=5)
        await transfer.action_validate()

        # Try to validate again
        transfer = await Transfer.filter(id=transfer.id).first()
        with self.assertRaises(Exception):
            await transfer.action_validate()

    async def test_confirm_non_draft_raises(self):
        """Cannot confirm a transfer that is not in Draft state."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=1,
        )
        await transfer.action_confirm()

        # Try to confirm again
        with self.assertRaises(Exception):
            await transfer.action_confirm()

    async def test_remaining_qty_computed_correctly(self):
        """TransferLine.remaining_qty = max(0, planned - done)."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")

        lot = await Lot.create(name="EDGE-REMAIN-LOT", product=self.lot_product, lot_type="Lot")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.lot_variant,
            quantity=10,
        )
        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        await line.compute_remaining_qty()
        self.assertAlmostEqual(line.remaining_qty, 10.0, places=2)

        # done_qty on a tracked line requires a lot (the constraint runs on update).
        await line.update(done_qty=3, lot=lot)
        line = await TransferLine.filter(id=line.id).first()
        await line.compute_remaining_qty()
        self.assertAlmostEqual(line.remaining_qty, 7.0, places=2)

    async def test_multiple_serial_receipts_accumulate_stock(self):
        """Two separate serial receipts accumulate stock correctly."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        for batch in range(2):
            transfer = await Transfer.create(
                transfer_type=self.receipt_type,
                warehouse=self.warehouse,
                source_location=self.supplier_location,
                dest_location=self.stock_location,
            )
            await TransferPlan.create(
                transfer=transfer,
                product_variant=self.serial_variant,
                quantity=3,
            )
            await transfer.action_confirm()
            await self._generate_lot_names(transfer)

            lines = await TransferLine.filter(transfer=transfer).all()
            for line in lines:
                await line.update(done_qty=1)
            await transfer.action_validate()

        # Total serial stock = 6 (3 + 3)
        serial_stocks = await StockLevel.filter(
            product_variant=self.serial_variant,
            location=self.stock_location,
        ).all()
        total_qty = sum(s.quantity for s in serial_stocks)
        self.assertAlmostEqual(total_qty, 6.0, places=2)

        # Should be 6 distinct lots
        self.assertEqual(len(serial_stocks), 6)
