# SPDX-License-Identifier: Apache-2.0
"""
Tests for reservation-aware consumption and reservation reconciliation.

Covers two guarantees:
  1. Enforcement — stock reserved by one document cannot be consumed by another
     (StockLevel.update_quantity refuses to dip below the reserved floor for strict
     products).
  2. Reconciliation — when a negative-stock move drives on-hand below the reserved
     level, the now-unbacked reservations are released and their deliveries fall back
     to Waiting, so the UI never shows a "Reserved" badge that has no stock behind it.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k "reconcile"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError


class TestReservationReconcile(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="Reconcile Co")

        self.stock_location = await Location.create(name="RC Stock", location_type="Storage")
        self.customer_location = await Location.create(name="RC Customer", location_type="Customer")

        self.warehouse = await Warehouse.create(name="RC Warehouse", code="RC-WH", company=self.company)

        self.delivery_type = await TransferType.create(
            name="RC Deliveries",
            code="RC-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="Partial",
        )

        # Strict product (default: cannot go negative).
        self.strict_product = await Product.create(
            name="RC Strict Product",
            track_inventory=True,
            tracking="None",
        )
        self.strict_variant = await ProductVariant.filter(product=self.strict_product).first()

        # Negative-stock-enabled product (consumption may overdraw on-hand).
        self.neg_product = await Product.create(
            name="RC Negative Product",
            track_inventory=True,
            tracking="None",
            allow_negative_stock=True,
        )
        self.neg_variant = await ProductVariant.filter(product=self.neg_product).first()

        for variant in (self.strict_variant, self.neg_variant):
            await StockLevel.update_quantity(
                product_variant=variant,
                location=self.stock_location,
                quantity_change=100,
            )

    async def _level(self, variant):
        StockLevel = get_model("StockLevel")
        level = await StockLevel.filter(product_variant=variant, location=self.stock_location).first()
        await level.compute_reserved_quantity()
        return level

    async def test_cannot_consume_below_reserved_floor(self):
        """A second document cannot ship stock another document has reserved."""
        StockReservation = get_model("StockReservation")
        StockLevel = get_model("StockLevel")

        # Document A reserves 80 of 100.
        await StockReservation.reserve_stock(
            product_variant=self.strict_variant,
            location=self.stock_location,
            quantity=80,
            origin_model="Test",
            origin_id=1,
            origin_reference="A",
        )

        # On-hand is 100, but only 20 are free. Consuming 21 must be blocked even
        # though raw on-hand (100 - 21 = 79) is still positive.
        with self.assertRaises(UserError):
            await StockLevel.update_quantity(
                product_variant=self.strict_variant,
                location=self.stock_location,
                quantity_change=-21,
            )

        # Consuming exactly the free 20 is allowed.
        await StockLevel.update_quantity(
            product_variant=self.strict_variant,
            location=self.stock_location,
            quantity_change=-20,
        )
        level = await self._level(self.strict_variant)
        self.assertEqual(level.quantity, 80)
        self.assertEqual(level.reserved_quantity, 80)

    async def test_negative_move_releases_unbacked_reservation(self):
        """A negative-stock overdraw releases the reservations it strands."""
        StockReservation = get_model("StockReservation")
        StockLevel = get_model("StockLevel")

        reservations = await StockReservation.reserve_stock(
            product_variant=self.neg_variant,
            location=self.stock_location,
            quantity=100,
            origin_model="Test",
            origin_id=2,
            origin_reference="B",
        )
        reservation_ids = [r.id for r in reservations]

        # Overdraw: ship 60 more than the 100 reserved is impossible, but a negative
        # product lets another move pull 40, leaving on-hand 60 < reserved 100.
        await StockLevel.update_quantity(
            product_variant=self.neg_variant,
            location=self.stock_location,
            quantity_change=-40,
            allow_negative=True,
        )

        level = await self._level(self.neg_variant)
        self.assertEqual(level.quantity, 60)
        # Reservation count was trimmed so reserved no longer exceeds on-hand.
        self.assertLessEqual(level.reserved_quantity, 60)

        released = await StockReservation.filter(id__in=reservation_ids, state="Released").all()
        self.assertTrue(released, "Unbacked reservation should have been released")

    async def test_reconcile_replans_delivery_to_what_is_left(self):
        """Full flow: a Ready delivery whose stock mostly vanishes keeps what is left."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.neg_variant,
            quantity=30,
        )
        await transfer.action_confirm()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Ready")
        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertTrue(lines)

        # Stock physically disappears (a count correction / overdraw elsewhere) to 5,
        # below the 30 reserved by this delivery.
        level = await StockLevel.filter(product_variant=self.neg_variant, location=self.stock_location).first()
        await level.update(quantity=5)
        await StockReservation.reconcile_stock_level(level)

        # The unbacked reservation is gone and the delivery is re-planned against what is
        # really there: it holds the 5 still on hand (Partial policy, so it stays Ready)
        # rather than advertising 30, and nothing it holds is unbacked.
        released = await StockReservation.filter(
            product_variant=self.neg_variant, state="Released").count()
        self.assertGreaterEqual(released, 1)
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Ready")
        remaining_lines = await TransferLine.filter(transfer=transfer).all()
        held = sum(line.planned_qty for line in remaining_lines if line.reservation_id)
        self.assertAlmostEqual(held, 5.0, places=3)
        level = await self._level(self.neg_variant)
        self.assertLessEqual(level.reserved_quantity, 5.0)

        # The plan (demand) survives so the delivery can reserve the rest later.
        plans = await TransferPlan.filter(transfer=transfer).all()
        self.assertEqual(len(plans), 1)

    async def test_partial_reservation_can_be_topped_up(self):
        """A partially-reserved (Ready) delivery still exposes Reserve, and topping up
        the remaining shortfall when stock arrives marks it fully reserved."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        StockLevel = get_model("StockLevel")

        # Demand 130 against only 100 on hand → partial reservation of 100.
        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.strict_variant, quantity=130)
        await transfer.action_confirm()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Ready")
        # Partially reserved → shortfall remains → Reserve button stays available.
        self.assertFalse(transfer.is_fully_reserved)

        # 50 more units arrive.
        await StockLevel.update_quantity(
            product_variant=self.strict_variant,
            location=self.stock_location,
            quantity_change=50,
        )

        # Topping up reserves the remaining 30 and closes the shortfall.
        await transfer.action_reserve_stock()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Ready")
        self.assertTrue(transfer.is_fully_reserved)
