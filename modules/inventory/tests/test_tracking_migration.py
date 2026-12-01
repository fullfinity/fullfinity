# SPDX-License-Identifier: Apache-2.0
"""
Tracking-toggle stock migration tests.

Changing a product's `tracking` while stock is on hand must reconcile that stock
through the audited move path instead of blocking or stranding it:

- Disable (Lot/Serial → None): every lotted level consolidates into the lot-less
  level at the same location. Lossless — on-hand and total value unchanged.
- Enable (None → Lot): stock moves onto a minted placeholder lot.
- Enable (None → Serial): stock explodes into one minted serial per unit.

Reservations follow the stock (re-peg on Lot/disable; released+re-reserved on
serial split). A picking mid-execution (Partially Consumed) blocks the toggle.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TrackingMigrationBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Warehouse = get_model("Warehouse")
        cls.admin = await cls.ensure_admin_user()
        cls.location = None
        warehouse = await Warehouse.filter().first()
        if warehouse:
            await warehouse.fetch_related("location_stock")
            cls.location = warehouse.location_stock

    async def _fifo_category(self):
        ProductCategory = get_model("ProductCategory")
        existing = await ProductCategory.filter(name="Track Mig FIFO").first()
        if existing:
            return existing
        return await ProductCategory.create(name="Track Mig FIFO", costing_method="FIFO")

    async def _make_product(self, tracking="None", name="Track Mig", costing="Standard"):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        vals = dict(
            name=f"{name} {tracking}",
            tracking=tracking,
            track_inventory=True,
            cost_price=10.0,
        )
        if costing == "FIFO":
            vals["category"] = await self._fifo_category()
        product = await Product.create(**vals)
        variant = await ProductVariant.filter(product=product).first()
        return product, variant

    async def _make_lot(self, product, name, serial=False):
        Lot = get_model("Lot")
        return await Lot.create(
            name=name, product=product, lot_type="Serial" if serial else "Lot"
        )

    async def _receive(self, variant, qty, lot=None):
        """Put `qty` on hand at the stock location via an audited adjustment."""
        TransferMove = get_model("TransferMove")
        await TransferMove.record(
            product_variant=variant,
            quantity=qty,
            dest_location=self.location,
            move_type="Adjustment",
            lot=lot,
            origin="test-seed",
        )

    async def _remove(self, variant, qty, lot=None):
        """Take `qty` back off hand at the stock location via an audited adjustment."""
        TransferMove = get_model("TransferMove")
        await TransferMove.record(
            product_variant=variant,
            quantity=qty,
            source_location=self.location,
            move_type="Adjustment",
            lot=lot,
            origin="test-drain",
        )

    async def _levels(self, variant):
        StockLevel = get_model("StockLevel")
        return await StockLevel.filter(product_variant=variant).prefetch_related("lot").all()

    async def _on_hand(self, variant):
        StockLevel = get_model("StockLevel")
        return await StockLevel.filter(product_variant=variant).sum("quantity") or 0


class TestDisableTracking(TrackingMigrationBase):
    async def test_disable_merges_lotted_into_lotless(self):
        if not self.admin or not self.location:
            self.skipTest("no admin/location fixture")
        product, variant = await self._make_product(tracking="Lot", name="DisMerge")
        lot_a = await self._make_lot(product, "MIG-A")
        lot_b = await self._make_lot(product, "MIG-B")
        await self._receive(variant, 6, lot=lot_a)
        await self._receive(variant, 4, lot=lot_b)
        self.assertAlmostEqual(await self._on_hand(variant), 10, places=2)

        await product.update(tracking="None")

        levels = await self._levels(variant)
        lotless = [l for l in levels if not l.lot]
        lotted = [l for l in levels if l.lot]
        self.assertEqual(len(lotted), 0, "no lotted row should remain, emptied ones included")
        self.assertEqual(len(lotless), 1, "all stock consolidates to one lot-less level")
        self.assertAlmostEqual(lotless[0].quantity, 10, places=2)
        self.assertAlmostEqual(await self._on_hand(variant), 10, places=2)

    async def test_disable_preserves_total_value(self):
        if not self.admin or not self.location:
            self.skipTest("no admin/location fixture")
        CostLayer = get_model("CostLayer")
        product, variant = await self._make_product(tracking="Lot", name="DisValue", costing="FIFO")
        lot_a = await self._make_lot(product, "VAL-A")
        await self._receive(variant, 5, lot=lot_a)

        def value():
            return CostLayer.filter(product_variant=variant, remaining_qty__gt=0)

        before = await value().all()
        val_before = sum((l.remaining_qty or 0) * (l.unit_cost or 0) for l in before)

        await product.update(tracking="None")

        after = await value().all()
        val_after = sum((l.remaining_qty or 0) * (l.unit_cost or 0) for l in after)
        self.assertAlmostEqual(val_before, val_after, places=2)


class TestEnableTracking(TrackingMigrationBase):
    async def test_enable_lot_mints_conversion_lot(self):
        if not self.admin or not self.location:
            self.skipTest("no admin/location fixture")
        product, variant = await self._make_product(tracking="None", name="EnLot")
        await self._receive(variant, 8)
        self.assertAlmostEqual(await self._on_hand(variant), 8, places=2)

        await product.update(tracking="Lot")

        levels = await self._levels(variant)
        lotted = [l for l in levels if l.lot]
        lotless = [l for l in levels if not l.lot]
        self.assertEqual(
            len(lotless), 0, "the emptied lot-less row is a dead key — it must not survive"
        )
        self.assertEqual(len(lotted), 1)
        self.assertAlmostEqual(lotted[0].quantity, 8, places=2)
        self.assertTrue(lotted[0].lot.name.startswith("CONV-"))
        self.assertAlmostEqual(await self._on_hand(variant), 8, places=2)

    async def test_enable_serial_explodes_per_unit(self):
        if not self.admin or not self.location:
            self.skipTest("no admin/location fixture")
        product, variant = await self._make_product(tracking="None", name="EnSerial")
        await self._receive(variant, 3)

        await product.update(tracking="Serial")

        levels = await self._levels(variant)
        self.assertEqual(len(levels), 3, "3 units → 3 serial levels, no lot-less row left over")
        for level in levels:
            self.assertIsNotNone(level.lot)
            self.assertAlmostEqual(level.quantity, 1, places=2)
        self.assertAlmostEqual(await self._on_hand(variant), 3, places=2)

    async def test_enable_serial_rejects_fractional(self):
        if not self.admin or not self.location:
            self.skipTest("no admin/location fixture")
        product, variant = await self._make_product(tracking="None", name="EnSerialFrac")
        await self._receive(variant, 2.5)
        with self.assertRaises(UserError):
            await product.update(tracking="Serial")


class TestDeadLevelPruning(TrackingMigrationBase):
    """After a tracking change the rows on the other side of the key can never hold
    stock again. Empty ones must not linger — they read as real 0 / 0 / 0 lines on
    Stock Levels and would seed a lot-less line on a tracked product's count sheet."""

    async def _lotless_rows(self, variant):
        StockLevel = get_model("StockLevel")
        return await StockLevel.filter(product_variant=variant, lot__isnull=True).all()

    async def test_enable_lot_leaves_no_empty_lotless_row(self):
        if not self.admin or not self.location:
            self.skipTest("no admin/location fixture")
        product, variant = await self._make_product(tracking="None", name="PruneEnable")
        await self._receive(variant, 5)
        self.assertEqual(len(await self._lotless_rows(variant)), 1)

        await product.update(tracking="Lot")

        self.assertEqual(
            len(await self._lotless_rows(variant)),
            0,
            "the row the stock was moved off must be dropped, not left at 0",
        )
        self.assertAlmostEqual(await self._on_hand(variant), 5, places=2)

    async def test_already_empty_lotless_row_is_dropped(self):
        """A row that was already at zero is never relabelled (there is nothing to
        move), so it would otherwise survive the migration untouched."""
        if not self.admin or not self.location:
            self.skipTest("no admin/location fixture")
        product, variant = await self._make_product(tracking="None", name="PruneEmpty")
        await self._receive(variant, 4)
        await self._remove(variant, 4)  # shipped out again — row sits at 0
        rows = await self._lotless_rows(variant)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0].quantity or 0, 0, places=2)

        await product.update(tracking="Lot")

        self.assertEqual(len(await self._lotless_rows(variant)), 0)

    async def test_spent_reservation_survives_its_pruned_row(self):
        """A Consumed/Released reservation is history a user still reads; pruning the
        empty row it points at must keep the record and null the link, not cascade."""
        if not self.admin or not self.location:
            self.skipTest("no admin/location fixture")
        StockReservation = get_model("StockReservation")
        product, variant = await self._make_product(tracking="None", name="PruneSpentRes")
        await self._receive(variant, 3)
        reservations = await StockReservation.reserve_stock(
            product_variant=variant,
            location=self.location,
            quantity=3,
            origin_model="Transfer",
            origin_id=999997,
            origin_reference="TEST-SPENT",
        )
        self.assertTrue(reservations)
        await reservations[0].consume(3)
        self.assertEqual(reservations[0].state, "Consumed")

        await product.update(tracking="Lot")

        self.assertEqual(len(await self._lotless_rows(variant)), 0)
        spent = await StockReservation.filter(id=reservations[0].id).first()
        self.assertIsNotNone(spent, "reservation history must outlive the pruned row")
        self.assertIsNone(spent.stock_level_id)

    async def test_live_reservation_keeps_its_row(self):
        """The guard: a row still promised to a document is never dropped. Staged
        directly — the migration re-pegs or releases live reservations first, so this
        state is an anomaly the prune must nonetheless refuse to clean up."""
        if not self.admin or not self.location:
            self.skipTest("no admin/location fixture")
        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")
        product, variant = await self._make_product(tracking="None", name="PruneLiveRes")
        await self._receive(variant, 2)
        await self._remove(variant, 2)
        row = (await self._lotless_rows(variant))[0]
        await StockReservation.create(
            product_variant=variant,
            location=self.location,
            stock_level=row,
            quantity=0,
            state="Reserved",
            origin_model="Transfer",
            origin_id=999996,
            origin_reference="TEST-LIVE",
        )

        await StockLevel.prune_dead_levels(variant, lotted=False)

        self.assertEqual(len(await self._lotless_rows(variant)), 1)


class TestReservationHandling(TrackingMigrationBase):
    async def test_disable_repegs_reservation(self):
        if not self.admin or not self.location:
            self.skipTest("no admin/location fixture")
        StockReservation = get_model("StockReservation")
        StockLevel = get_model("StockLevel")
        product, variant = await self._make_product(tracking="Lot", name="ResRepeg")
        lot_a = await self._make_lot(product, "RES-A")
        await self._receive(variant, 5, lot=lot_a)

        reservations = await StockReservation.reserve_stock(
            product_variant=variant,
            location=self.location,
            quantity=2,
            lot=lot_a,
            origin_model="Transfer",
            origin_id=999999,
            origin_reference="TEST-RES",
        )
        self.assertTrue(reservations)

        await product.update(tracking="None")

        # The reservation now sits on the lot-less level (lot cleared), still 2 units.
        res = await StockReservation.filter(id=reservations[0].id).prefetch_related(
            "stock_level"
        ).first()
        self.assertEqual(res.state, "Reserved")
        self.assertIsNone(res.lot_id)
        await res.stock_level.fetch_related("lot")
        self.assertIsNone(res.stock_level.lot)

    async def test_inflight_picking_blocks_toggle(self):
        if not self.admin or not self.location:
            self.skipTest("no admin/location fixture")
        StockReservation = get_model("StockReservation")
        product, variant = await self._make_product(tracking="Lot", name="ResBlock")
        lot_a = await self._make_lot(product, "BLK-A")
        await self._receive(variant, 5, lot=lot_a)

        reservations = await StockReservation.reserve_stock(
            product_variant=variant,
            location=self.location,
            quantity=3,
            lot=lot_a,
            origin_model="Transfer",
            origin_id=999998,
            origin_reference="TEST-INFLIGHT",
        )
        # Simulate a picking mid-execution: part of the reservation is consumed.
        await reservations[0].consume(1)
        self.assertEqual(reservations[0].state, "Partially Consumed")

        with self.assertRaises(UserError):
            await product.update(tracking="None")
