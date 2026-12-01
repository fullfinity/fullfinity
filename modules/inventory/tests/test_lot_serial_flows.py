# SPDX-License-Identifier: Apache-2.0
"""
Tests for lot/serial tracking through complete transfer workflows.

Covers receipt with lot assignment, delivery with lot consumption,
serial uniqueness enforcement, multiple lots in one transfer,
FIFO reservation ordering for lot-tracked products, serial explosion,
lot_name generation/resolution, backorders with lots, and mixed products.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k "test_lot_serial"
"""

import re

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
            backorder_policy="Ask",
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
            track_inventory=True,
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
            track_inventory=True,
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
            track_inventory=True,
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
            track_inventory=True,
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


class TestLotReassignment(LotFlowTestBase):
    """Re-assigning the lot on a reserved delivery line moves the reservation with it.

    The lot on an outbound line states which stock the pick takes, so the reservation has
    to follow it. If it doesn't, the line reports stock reserved against a lot it no longer
    names, and that stock stays unavailable to every other document.
    """

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        self.product = await Product.create(
            name="Lot Reassign Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.lot_a = await Lot.create(name="LOT-RE-A", product=self.product, lot_type="Lot")
        self.lot_b = await Lot.create(name="LOT-RE-B", product=self.product, lot_type="Lot")
        self.lot_thin = await Lot.create(name="LOT-RE-THIN", product=self.product, lot_type="Lot")

        for lot, qty in ((self.lot_a, 5), (self.lot_b, 5), (self.lot_thin, 1)):
            await StockLevel.update_quantity(
                product_variant=self.variant,
                location=self.stock_location,
                quantity_change=qty,
                lot=lot,
            )

    async def _confirmed_delivery(self, quantity=2, lot=None):
        """A confirmed delivery reserving `quantity` from `lot` (defaults to LOT-A)."""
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
            product_variant=self.variant,
            quantity=quantity,
            lot=lot or self.lot_a,
        )
        await transfer.action_confirm()
        line = await TransferLine.filter(transfer=transfer).first()
        return transfer, line

    async def _reserved_on(self, lot):
        """Quantity currently reserved against `lot` at the stock location."""
        StockLevel = get_model("StockLevel")
        level = await StockLevel.filter(
            product_variant=self.variant, location=self.stock_location, lot=lot
        ).first()
        if not level:
            return 0
        await level.compute_reserved_quantity()
        return level.reserved_quantity or 0

    async def test_changing_lot_moves_the_reservation(self):
        transfer, line = await self._confirmed_delivery()
        self.assertAlmostEqual(await self._reserved_on(self.lot_a), 2, places=2)

        await line.update(lot=self.lot_b)

        line = await get_model("TransferLine").filter(id=line.id).prefetch_related(
            "reservation", "lot"
        ).first()
        self.assertEqual(line.lot.id, self.lot_b.id)
        self.assertIsNotNone(line.reservation, "the line must still hold a reservation")
        await line.reservation.fetch_related("lot")
        self.assertEqual(line.reservation.lot.id, self.lot_b.id)
        self.assertEqual(line.reservation.state, "Reserved")
        self.assertAlmostEqual(line.planned_qty, 2, places=2)
        self.assertAlmostEqual(await self._reserved_on(self.lot_b), 2, places=2)
        self.assertAlmostEqual(
            await self._reserved_on(self.lot_a), 0, places=2, msg="the old lot must be freed"
        )

    async def test_clearing_lot_releases_the_reservation(self):
        transfer, line = await self._confirmed_delivery()
        old_reservation_id = line.reservation_id

        await line.update(lot=None)

        line = await get_model("TransferLine").filter(id=line.id).first()
        self.assertIsNone(line.reservation_id, "a line with no lot holds nothing")
        self.assertAlmostEqual(line.planned_qty, 0, places=2)
        self.assertAlmostEqual(
            await self._reserved_on(self.lot_a), 0, places=2, msg="the stock must go back on offer"
        )
        released = await get_model("StockReservation").filter(id=old_reservation_id).first()
        self.assertEqual(released.state, "Released")
        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Waiting")

    async def test_assigning_a_lot_back_reserves_the_outstanding_demand(self):
        """Clear then re-assign — the second save must reserve again, not leave the line empty."""
        transfer, line = await self._confirmed_delivery()
        await line.update(lot=None)

        line = await get_model("TransferLine").filter(id=line.id).first()
        await line.update(lot=self.lot_b)

        line = await get_model("TransferLine").filter(id=line.id).prefetch_related("reservation").first()
        self.assertIsNotNone(line.reservation)
        self.assertAlmostEqual(line.planned_qty, 2, places=2)
        self.assertAlmostEqual(await self._reserved_on(self.lot_b), 2, places=2)
        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Ready")

    async def test_reserve_stock_refills_the_emptied_line(self):
        """Clear the lot, save, hit Reserve Stock: the emptied row gets filled back in. A new
        row beside it would leave the blank one there forever — the Reservations tab would
        show two rows for one pick, one of them holding nothing."""
        TransferLine = get_model("TransferLine")
        transfer, line = await self._confirmed_delivery()
        await line.update(lot=None)

        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        await transfer.action_reserve_stock()

        lines = await TransferLine.filter(transfer=transfer).prefetch_related("lot").all()
        self.assertEqual(len(lines), 1, "the emptied row is refilled, not duplicated")
        self.assertEqual(lines[0].id, line.id, "and it is the same row the user was editing")
        self.assertIsNotNone(lines[0].lot)
        self.assertAlmostEqual(lines[0].planned_qty, 2, places=2)
        self.assertIsNotNone(lines[0].reservation_id)

    async def test_lot_without_enough_stock_is_refused(self):
        """The user named this lot for this pick — a lot that can't cover it is their call,
        so it fails loudly and the line keeps the lot it was already holding."""
        transfer, line = await self._confirmed_delivery()

        with self.assertRaises(UserError):
            await line.update(lot=self.lot_thin)

        self.assertAlmostEqual(await self._reserved_on(self.lot_thin), 0, places=2)

    async def test_clearing_lot_zeroes_the_shown_quantity_before_save(self):
        """On screen, the reserved figure has to follow the picker immediately — otherwise
        the row reads '2 reserved' against no lot until the form is saved."""
        transfer, line = await self._confirmed_delivery()
        self.assertAlmostEqual(line.planned_qty, 2, places=2)

        line.lot = None
        await line.on_lot_change()

        self.assertAlmostEqual(line.planned_qty, 0, places=2)

    async def test_relinking_the_same_lot_restores_the_shown_quantity(self):
        """Clear then pick the same lot again: the figure has to come back, or the row now
        lies the other way round and claims the line will pick nothing."""
        transfer, line = await self._confirmed_delivery()

        line.lot = None
        await line.on_lot_change()
        self.assertAlmostEqual(line.planned_qty, 0, places=2)

        line.lot = self.lot_a
        await line.on_lot_change()
        self.assertAlmostEqual(line.planned_qty, 2, places=2)

    async def test_picking_a_lot_after_a_saved_clear_shows_what_it_can_give(self):
        """Once the clear is saved the claim is gone, so the figure comes from the demand the
        line still owes — capped by what that lot can actually spare."""
        transfer, line = await self._confirmed_delivery()
        await line.update(lot=None)

        line = await get_model("TransferLine").filter(id=line.id).first()
        line.lot = self.lot_b
        await line.on_lot_change()
        self.assertAlmostEqual(line.planned_qty, 2, places=2)

        line.lot = self.lot_thin  # only 1 on hand
        await line.on_lot_change()
        self.assertAlmostEqual(line.planned_qty, 1, places=2)

    async def test_cleared_lot_is_not_echoed_back_to_the_client(self):
        """The client sent the clear; hearing it back as a value makes it read as "nothing
        changed" and drops it from the save — which is how an unlinked lot came back."""
        TransferLine = get_model("TransferLine")
        transfer, line = await self._confirmed_delivery()

        # What the ui-effect endpoint builds from the row after the picker is emptied.
        pending = await TransferLine.new(
            {"id": line.id, "lot": None, "planned_qty": line.planned_qty, "transfer": transfer.id},
            False,
        )
        pending, changed = await pending.trigger_ui_effects("lot")

        self.assertIsNone(pending.lot, "the effect must not put the cleared lot back")
        self.assertNotIn("lot", changed, "the user's own clear is not news to the client")
        self.assertIn("planned_qty", changed, "what the effect DID change is reported")
        self.assertAlmostEqual(pending.planned_qty, 0, places=2)

    async def test_switching_lot_keeps_the_shown_quantity(self):
        """A different lot still holds the same amount once saved — zeroing it here would
        flash a wrong number and then put it back."""
        transfer, line = await self._confirmed_delivery()

        line.lot = self.lot_b
        await line.on_lot_change()

        self.assertAlmostEqual(line.planned_qty, 2, places=2)

    async def test_receipt_line_quantity_is_left_alone(self):
        """A receipt line's quantity is demand, not a claim — it has no reservation to give
        up, so an empty lot must not zero it."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=7)
        await transfer.action_confirm()
        line = await TransferLine.filter(transfer=transfer).first()

        line.lot = None
        await line.on_lot_change()

        self.assertAlmostEqual(line.planned_qty, 7, places=2)

    async def test_lot_change_blocked_mid_pick(self):
        """A partially-consumed reservation is a picking in progress; relabelling it would
        falsify what was already handled."""
        transfer, line = await self._confirmed_delivery()
        await line.fetch_related("reservation")
        await line.reservation.consume(1)

        with self.assertRaises(UserError):
            await line.update(lot=self.lot_b)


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
            track_inventory=True,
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

        # Reading the record computes it: one grouped query over the lot's physical stock.
        lot = await Lot.filter(id=self.lot.id).first()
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

        # No compute to invoke: the field is an `aggregate=`, so reading the record IS the query.
        lot = await Lot.filter(id=self.lot.id).first()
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
            track_inventory=True,
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.lot_product = await Product.create(
            name="Lot Explosion Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.lot_variant = await ProductVariant.filter(product=self.lot_product).first()

        self.untracked_product = await Product.create(
            name="Untracked Product",
            track_inventory=True,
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
            track_inventory=True,
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.lot_product = await Product.create(
            name="Gen Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.lot_variant = await ProductVariant.filter(product=self.lot_product).first()

        self.no_track_product = await Product.create(
            name="Gen NoTrack Product",
            track_inventory=True,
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
        """Each serial line gets a unique SN-XXXXX name."""
        TransferLine = get_model("TransferLine")

        transfer = await self._create_confirmed_receipt([(self.serial_variant, 3)])
        await self._generate_lot_names(transfer)

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 3)

        lot_names = [line.lot_name for line in lines]
        # All should be set
        for name in lot_names:
            self.assertIsNotNone(name)
            self.assertTrue(name.startswith("SN-"))
        # All should be unique
        self.assertEqual(len(set(lot_names)), 3)

    async def test_generate_lot_names_shared_per_product(self):
        """All lot-tracked lines for the same product share one LOT-XXXXX name."""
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
            self.assertTrue(name.startswith("LOT-"))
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
        self.assertTrue(lines[1].lot_name.startswith("SN-"))
        self.assertTrue(lines[2].lot_name.startswith("SN-"))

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

    async def test_open_wizard_passes_ctx_and_prefills_products(self):
        """The Transfer button must open the wizard with a ctx (not context) key so
        _default_get receives the transfer — otherwise the wizard opens with no
        transfer linked and no products pre-selected. Guards the real UI path that
        the other tests bypass by constructing the wizard directly.
        """
        LotGenerateWizard = get_model("LotGenerateWizard")

        transfer = await self._create_confirmed_receipt(
            [
                (self.serial_variant, 2),
                (self.lot_variant, 5),
                (self.no_track_variant, 3),
            ]
        )

        action = await transfer.action_generate_lot_names()

        # Wizard chrome: proper title and the ctx key the frontend actually reads.
        self.assertEqual(action["type"], "wizard")
        self.assertEqual(action["title"], "Generate Lot/Serial Numbers")
        self.assertIn("ctx", action)
        self.assertNotIn("context", action)
        self.assertEqual(action["ctx"]["default_transfer"], transfer.id)
        self.assertEqual(action["ctx"]["active_id"], transfer.id)

        # _default_get, driven by that ctx, links the transfer and pre-selects only
        # the lot/serial-tracked products on the picking (never the untracked one).
        defaults = await LotGenerateWizard._default_get(action["ctx"])
        self.assertEqual(defaults["transfer"], transfer.id)

        prefilled_ids = {p.id for p in defaults["products"]}
        self.assertEqual(prefilled_ids, {self.serial_product.id, self.lot_product.id})
        self.assertNotIn(self.no_track_product.id, prefilled_ids)

        # And the wizard built from those defaults generates names (no "No transfer
        # linked" error), proving the end-to-end open→generate path works.
        wizard = await LotGenerateWizard.new(
            {
                "transfer": defaults["transfer"],
                "products": [p.id for p in defaults["products"]],
            },
            init_mode=False,
        )
        await wizard.action_generate()

        TransferLine = get_model("TransferLine")
        named = [l for l in await TransferLine.filter(transfer=transfer).all() if l.lot_name]
        # 2 serial lines + 1 lot line = 3 named; the untracked line stays unnamed.
        self.assertEqual(len(named), 3)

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

        serial_lines = [l for l in lines if l.lot_name and l.lot_name.startswith("SN-")]
        lot_lines = [l for l in lines if l.lot_name and l.lot_name.startswith("LOT-")]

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

        # Take the trailing digits rather than splitting on a separator. The sequence
        # prefix is the customer's to change and ours has already moved once ("SN/" ->
        # "SN-"), which broke this test while the behaviour it checks was never at issue.
        numbers = [int(re.search(r"(\d+)$", n).group(1)) for n in names]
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
            track_inventory=True,
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.lot_product = await Product.create(
            name="Resolve Lot Product",
            track_inventory=True,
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
            self.assertTrue(name.startswith("SN-"))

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
            track_inventory=True,
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.lot_product = await Product.create(
            name="LotNameVal Lot",
            track_inventory=True,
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
            track_inventory=True,
            tracking="Lot",
        )
        self.variant_a = await ProductVariant.filter(product=self.product_a).first()

        self.product_b = await Product.create(
            name="UniqLot Product B",
            track_inventory=True,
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
            track_inventory=True,
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.lot_product = await Product.create(
            name="Mixed Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.lot_variant = await ProductVariant.filter(product=self.lot_product).first()

        self.plain_product = await Product.create(
            name="Mixed Plain Product",
            track_inventory=True,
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
            track_inventory=True,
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
            backorder_policy="Ask",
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

        await transfer.with_ctx(create_backorder=True).action_validate()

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

        await transfer.with_ctx(create_backorder=True).action_validate()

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
        await transfer.with_ctx(create_backorder=True).action_validate()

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
            track_inventory=True,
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
            backorder_policy="Ask",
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

        await transfer.with_ctx(create_backorder=True).action_validate()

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
        await transfer.with_ctx(create_backorder=True).action_validate()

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
            track_inventory=True,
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
            track_inventory=True,
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.lot_product = await Product.create(
            name="Edge Lot Product",
            track_inventory=True,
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


def _named(name, offered):
    """Is `name` among the offered options? They carry an availability suffix."""
    return any(option == name or option.startswith(f"{name} ·") for option in offered)


class TestLotPickerScope(LotFlowTestBase):
    """The lot picker on a transfer line offers only lots that pick can actually take.

    Scoping it by product alone listed every lot ever created for the product — empty ones,
    ones sitting in another warehouse, ones on hold — and `_sync_reservation_to_lot` then
    refused most of them at the save. The options and the rule have to agree.
    """

    async def setUp(self):
        await super().setUp()
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        self.other_location = await Location.create(name="LF Other Stock", location_type="Storage")

        self.product = await Product.create(
            name="Picker Scope Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.lot_stocked = await Lot.create(name="PS-STOCKED", product=self.product, lot_type="Lot")
        self.lot_empty = await Lot.create(name="PS-EMPTY", product=self.product, lot_type="Lot")
        self.lot_held = await Lot.create(name="PS-HELD", product=self.product, lot_type="Lot")
        self.lot_elsewhere = await Lot.create(name="PS-ELSEWHERE", product=self.product, lot_type="Lot")

        for lot, location, qty in (
            (self.lot_stocked, self.stock_location, 10),
            (self.lot_held, self.stock_location, 10),
            (self.lot_elsewhere, self.other_location, 10),
        ):
            await StockLevel.update_quantity(
                product_variant=self.variant,
                location=location,
                quantity_change=qty,
                lot=lot,
            )
        # PS-EMPTY exists as a record but has never held stock — the shipped-out lot that
        # made the old picker mostly a list of numbers that are gone.
        await self.lot_held.update(lot_state="On Hold")

    async def _offered(self, line):
        """The lot names the picker on `line` offers, driven exactly as the client does."""
        from fullfinity.engine.context import name_search_ctx

        Lot = get_model("Lot")
        from fullfinity.engine.Q import Q

        token = name_search_ctx.set({"pick_line": line.id})
        try:
            # The client also sends the field's own `filter:` — lots of this line's product.
            results = await Lot.name_search(filters=Q(product=self.product.id))
        finally:
            name_search_ctx.reset(token)
        # Display names, not raw names: the option carries the lot's available quantity, and
        # that suffix is part of what the user is offered.
        return {lot.display_name for lot in results}

    async def _delivery_line(self, quantity=2, lot=None):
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
            product_variant=self.variant,
            quantity=quantity,
            lot=lot,
        )
        await transfer.action_confirm()
        return transfer, await TransferLine.filter(transfer=transfer).first()

    async def test_picker_offers_only_lots_with_stock_here(self):
        _transfer, line = await self._delivery_line(lot=self.lot_stocked)

        offered = await self._offered(line)

        self.assertTrue(_named("PS-STOCKED", offered))
        self.assertFalse(_named("PS-EMPTY", offered), "a lot that has never held stock is not pickable")
        self.assertFalse(_named("PS-HELD", offered), "an On Hold lot is not pickable")
        self.assertFalse(
            _named("PS-ELSEWHERE", offered), "stock in another location is not this line's to take"
        )

    async def test_picker_keeps_the_lot_the_line_already_holds(self):
        """The line's own reservation is what consumed that lot's spare stock, so an
        availability scan alone would drop the current value out of its own picker."""
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        # A lot with exactly enough for this line and nothing to spare afterwards.
        lot_exact = await Lot.create(name="PS-EXACT", product=self.product, lot_type="Lot")
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=2,
            lot=lot_exact,
        )
        _transfer, line = await self._delivery_line(quantity=2, lot=lot_exact)
        line = await get_model("TransferLine").filter(id=line.id).prefetch_related("lot").first()
        self.assertEqual(line.lot.id, lot_exact.id)

        offered = await self._offered(line)

        self.assertTrue(_named("PS-EXACT", offered))

    async def test_recalled_lots_are_not_offered(self):
        """Recalled on a lot the line does NOT hold — a recalled lot it DOES hold stays
        offered as the current value, so the user can see it and pick their way off it."""
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        lot_other = await Lot.create(name="PS-OTHER", product=self.product, lot_type="Lot")
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=10,
            lot=lot_other,
        )
        _transfer, line = await self._delivery_line(lot=lot_other)
        await self.lot_stocked.update(lot_state="Recalled")

        offered = await self._offered(line)

        self.assertFalse(_named("PS-STOCKED", offered))
        self.assertTrue(_named("PS-OTHER", offered))

    async def test_receipt_line_picker_is_not_narrowed(self):
        """A receipt names lots that do not exist in stock yet. Scoping it to what is on the
        shelf would leave an empty picker for a legitimate entry."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=5)
        await transfer.action_confirm()
        line = await TransferLine.filter(transfer=transfer).first()

        offered = await self._offered(line)

        self.assertEqual(
            offered, {"PS-STOCKED", "PS-EMPTY", "PS-HELD", "PS-ELSEWHERE"},
            "a receipt keeps the whole registry, unannotated — none of it is on a shelf yet",
        )

    async def test_a_pick_that_reserves_nothing_is_still_scoped(self):
        """A "To Order" plan and a `None`-policy type hold no reservation and still take the
        goods off our shelf, so their lot cell is as much a choice of which stock leaves as
        any other pick's. Keying the scope on "does it reserve" left exactly these unscoped."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferType = get_model("TransferType")

        loose_type = await TransferType.create(
            name="LF Loose Deliveries",
            code="LF-OUT-LOOSE",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="None",
        )
        transfer = await Transfer.create(
            transfer_type=loose_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=2)
        await transfer.action_confirm()
        line = await TransferLine.filter(transfer=transfer).first()
        self.assertIsNone(line.reservation_id, "a None-policy line reserves nothing")

        offered = await self._offered(line)

        self.assertTrue(_named("PS-STOCKED", offered))
        self.assertFalse(_named("PS-EMPTY", offered))
        self.assertFalse(_named("PS-HELD", offered))
        self.assertFalse(_named("PS-ELSEWHERE", offered))

    async def test_the_option_says_how_much_the_lot_has(self):
        """Which lot to take from is a decision about quantity, and a bare list of numbers
        cannot inform it."""
        _transfer, line = await self._delivery_line(lot=self.lot_stocked)

        offered = await self._offered(line)

        self.assertIn("PS-STOCKED · 10 available", offered)

    async def test_reserved_reads_the_claim_not_the_quantity(self):
        """The column that used to say "Qty Reserved" was the line's quantity, which on a
        line that reserves nothing is simply the demand — 60 units "reserved" against a
        blank lot. Reading the reservation itself cannot lie."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferType = get_model("TransferType")

        # A line that genuinely holds stock: quantity and reserved agree.
        _transfer, line = await self._delivery_line(quantity=2, lot=self.lot_stocked)
        line = await TransferLine.filter(id=line.id).first()
        await line.compute_reserved_qty()
        self.assertAlmostEqual(line.planned_qty, 2, places=2)
        self.assertAlmostEqual(line.reserved_qty, 2, places=2)

        # A line that reserves nothing: it still carries its quantity, and holds nothing.
        loose_type = await TransferType.create(
            name="LF Loose Deliveries 2",
            code="LF-OUT-LOOSE-2",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="None",
        )
        transfer = await Transfer.create(
            transfer_type=loose_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=60)
        await transfer.action_confirm()
        loose = await TransferLine.filter(transfer=transfer).first()
        await loose.compute_reserved_qty()
        self.assertAlmostEqual(loose.planned_qty, 60, places=2, msg="it still carries the demand")
        self.assertAlmostEqual(loose.reserved_qty, 0, places=2, msg="nothing is held for it")

    async def test_other_lot_pickers_are_unaffected(self):
        """No `pick_line` in context — every other Lot picker in the product keeps its
        existing scope."""
        Lot = get_model("Lot")
        from fullfinity.engine.Q import Q

        results = await Lot.name_search(filters=Q(product=self.product.id))

        self.assertEqual(
            {lot.name for lot in results},
            {"PS-STOCKED", "PS-EMPTY", "PS-HELD", "PS-ELSEWHERE"},
        )


class TestLineSplitOnPick(LotFlowTestBase):
    """Splitting a reserved delivery line moves the reservations onto the parts.

    Reservation splits a line when the stock it found sat in more than one bin; nothing
    split one by LOT, so a pick drawing 3 from one batch and 2 from another could not be
    recorded at all — the lot cell holds one value and the grid refuses hand-added rows.
    """

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        self.product = await Product.create(
            name="Split Pick Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.lot_a = await Lot.create(name="SP-A", product=self.product, lot_type="Lot")
        self.lot_b = await Lot.create(name="SP-B", product=self.product, lot_type="Lot")
        self.lot_thin = await Lot.create(name="SP-THIN", product=self.product, lot_type="Lot")

        for lot, qty in ((self.lot_a, 3), (self.lot_b, 10), (self.lot_thin, 1)):
            await StockLevel.update_quantity(
                product_variant=self.variant,
                location=self.stock_location,
                quantity_change=qty,
                lot=lot,
            )

    async def _delivery(self, quantity=5, lot=None):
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
            product_variant=self.variant,
            quantity=quantity,
            lot=lot or self.lot_b,
        )
        await transfer.action_confirm()
        return transfer, await TransferLine.filter(transfer=transfer).first()

    async def _wizard(self, line, parts):
        """Open the split wizard on `line` and set its grid to `parts`.

        Drives it the way the client does: the row button opens it, `_default_get` seeds
        the grid, and the posted rows replace that seed.
        """
        Wizard = get_model("TransferLineSplitWizard")
        WizardLine = get_model("TransferLineSplitWizardLine")

        action = await line.action_split_line()
        self.assertEqual(action["model"], "TransferLineSplitWizard")

        rows = []
        for lot, qty, name in parts:
            rows.append(
                await WizardLine.new(
                    {"lot": lot, "quantity": qty, "lot_name": name},
                    init_mode=False,
                    _skip_defaults=True,
                )
            )
        return await Wizard.new(
            {"line": line.id, "lines": rows},
            init_mode=False,
        )

    async def _reserved_on(self, lot):
        StockLevel = get_model("StockLevel")
        level = await StockLevel.filter(
            product_variant=self.variant, location=self.stock_location, lot=lot
        ).first()
        if not level:
            return 0
        await level.compute_reserved_quantity()
        return level.reserved_quantity or 0

    async def test_split_across_two_lots_repoints_the_reservations(self):
        transfer, line = await self._delivery(quantity=5)
        self.assertAlmostEqual(await self._reserved_on(self.lot_b), 5, places=2)

        wizard = await self._wizard(line, [(self.lot_a, 3, None), (self.lot_b, 2, None)])
        await wizard.action_split()

        TransferLine = get_model("TransferLine")
        lines = await TransferLine.filter(transfer=transfer).prefetch_related("lot", "reservation").all()
        self.assertEqual(len(lines), 2, "the line became two")
        by_lot = {l.lot.name: l for l in lines}
        self.assertEqual(set(by_lot), {"SP-A", "SP-B"})
        self.assertAlmostEqual(by_lot["SP-A"].planned_qty, 3, places=2)
        self.assertAlmostEqual(by_lot["SP-B"].planned_qty, 2, places=2)
        for part in lines:
            self.assertIsNotNone(part.reservation, "every part holds its own reservation")
            self.assertEqual(part.reservation.state, "Reserved")

        self.assertAlmostEqual(await self._reserved_on(self.lot_a), 3, places=2)
        self.assertAlmostEqual(
            await self._reserved_on(self.lot_b), 2, places=2, msg="the rest goes back on offer"
        )
        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Ready")

    async def test_first_part_keeps_the_original_line(self):
        """The split must not replace the row with strangers — anything pointing at the
        line (its reservation history, a batch pick) still finds it."""
        _transfer, line = await self._delivery(quantity=5)
        original_id = line.id

        wizard = await self._wizard(line, [(self.lot_b, 2, None), (self.lot_a, 3, None)])
        await wizard.action_split()

        TransferLine = get_model("TransferLine")
        kept = await TransferLine.filter(id=original_id).prefetch_related("lot").first()
        self.assertIsNotNone(kept, "the original row survives the split")
        self.assertEqual(kept.lot.name, "SP-B")
        self.assertAlmostEqual(kept.planned_qty, 2, places=2)

    async def test_parts_must_add_up_to_the_line(self):
        _transfer, line = await self._delivery(quantity=5)

        wizard = await self._wizard(line, [(self.lot_a, 3, None), (self.lot_b, 1, None)])

        with self.assertRaises(UserError) as ctx:
            await wizard.action_split()
        self.assertIn("add up", str(ctx.exception))
        # Nothing moved.
        self.assertAlmostEqual(await self._reserved_on(self.lot_b), 5, places=2)

    async def test_a_part_a_lot_cannot_cover_is_refused_before_anything_moves(self):
        _transfer, line = await self._delivery(quantity=5)

        wizard = await self._wizard(line, [(self.lot_thin, 4, None), (self.lot_b, 1, None)])

        with self.assertRaises(UserError) as ctx:
            await wizard.action_split()
        self.assertIn("SP-THIN", str(ctx.exception))
        self.assertAlmostEqual(
            await self._reserved_on(self.lot_b), 5, places=2, msg="the original hold stands"
        )

    async def test_the_same_lot_twice_is_not_a_split(self):
        _transfer, line = await self._delivery(quantity=5)

        wizard = await self._wizard(line, [(self.lot_b, 3, None), (self.lot_b, 2, None)])

        with self.assertRaises(UserError) as ctx:
            await wizard.action_split()
        self.assertIn("SP-B", str(ctx.exception))

    async def test_a_pick_part_must_name_a_lot(self):
        _transfer, line = await self._delivery(quantity=5)

        wizard = await self._wizard(line, [(self.lot_a, 3, None), (None, 2, None)])

        with self.assertRaises(UserError) as ctx:
            await wizard.action_split()
        self.assertIn("lot", str(ctx.exception).lower())

    async def test_splitting_the_line_it_already_holds_is_allowed(self):
        """The line's own reservation is the stock being divided — measuring the parts
        against the free pool alone would refuse every split of a reserved line."""
        _transfer, line = await self._delivery(quantity=5)

        wizard = await self._wizard(line, [(self.lot_b, 4, None), (self.lot_a, 1, None)])
        await wizard.action_split()

        self.assertAlmostEqual(await self._reserved_on(self.lot_b), 4, places=2)
        self.assertAlmostEqual(await self._reserved_on(self.lot_a), 1, places=2)

    async def test_done_quantity_follows_the_parts(self):
        """What is already handled is divided the same way the demand is — leaving it all
        on the first part would report units picked from a lot holding a fraction of them."""
        _transfer, line = await self._delivery(quantity=5)
        await line.update(done_qty=4)

        wizard = await self._wizard(line, [(self.lot_b, 2, None), (self.lot_a, 3, None)])
        await wizard.action_split()

        TransferLine = get_model("TransferLine")
        lines = await TransferLine.filter(transfer=line.transfer_id).prefetch_related("lot").all()
        by_lot = {l.lot.name: l for l in lines}
        self.assertAlmostEqual(by_lot["SP-B"].done_qty, 2, places=2)
        self.assertAlmostEqual(by_lot["SP-A"].done_qty, 2, places=2)
        self.assertAlmostEqual(
            sum(l.done_qty or 0 for l in lines), 4, places=2, msg="the total is preserved"
        )


class TestLineSplitOnReceipt(LotFlowTestBase):
    """A receipt names lots that do not exist yet, so its split labels rather than allocates.

    Ten serial-tracked units arriving on one line used to be unrecordable: the line held one
    lot name, and Generate Lot/Serial stamped a single serial across all ten.
    """

    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.product = await Product.create(
            name="Split Receipt Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.serial_product = await Product.create(
            name="Split Receipt Serial",
            track_inventory=True,
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

    async def _receipt(self, variant, quantity):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=variant, quantity=quantity)
        await transfer.action_confirm()
        return transfer, await TransferLine.filter(transfer=transfer).first()

    async def _wizard(self, line, parts):
        Wizard = get_model("TransferLineSplitWizard")
        WizardLine = get_model("TransferLineSplitWizardLine")

        rows = []
        for lot, qty, name in parts:
            rows.append(
                await WizardLine.new(
                    {"lot": lot, "quantity": qty, "lot_name": name},
                    init_mode=False,
                    _skip_defaults=True,
                )
            )
        return await Wizard.new({"line": line.id, "lines": rows}, init_mode=False)

    async def test_receipt_split_carries_lot_names_and_reserves_nothing(self):
        transfer, line = await self._receipt(self.variant, 10)

        wizard = await self._wizard(line, [(None, 6, "RCV-A"), (None, 4, "RCV-B")])
        await wizard.action_split()

        TransferLine = get_model("TransferLine")
        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 2)
        by_name = {l.lot_name: l for l in lines}
        self.assertEqual(set(by_name), {"RCV-A", "RCV-B"})
        self.assertAlmostEqual(by_name["RCV-A"].planned_qty, 6, places=2)
        self.assertAlmostEqual(by_name["RCV-B"].planned_qty, 4, places=2)
        for part in lines:
            self.assertIsNone(part.reservation_id, "a receipt allocates nothing")

    async def test_receipt_split_validates_into_separate_lots(self):
        """The whole point: the goods land as two real lots with the right quantities."""
        transfer, line = await self._receipt(self.variant, 10)
        wizard = await self._wizard(line, [(None, 6, "RCV-SPLIT-A"), (None, 4, "RCV-SPLIT-B")])
        await wizard.action_split()

        TransferLine = get_model("TransferLine")
        for part in await TransferLine.filter(transfer=transfer).all():
            await part.update(done_qty=part.planned_qty)
        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        await transfer.action_validate()

        StockLevel = get_model("StockLevel")
        levels = (
            await StockLevel.filter(product_variant=self.variant, location=self.stock_location)
            .prefetch_related("lot")
            .all()
        )
        on_hand = {l.lot.name: l.quantity for l in levels if l.lot}
        self.assertEqual(on_hand, {"RCV-SPLIT-A": 6.0, "RCV-SPLIT-B": 4.0})

    async def test_a_serial_line_has_nothing_to_split(self):
        """A serial IS one unit, so explosion already made one line per unit. Refused at the
        door, with the reason — not left to fail the arithmetic with a message about
        quantities, which would not explain why."""
        TransferLine = get_model("TransferLine")
        transfer, _line = await self._receipt(self.serial_variant, 3)

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 3, "the plan already exploded to one line per serial")

        with self.assertRaises(UserError) as ctx:
            await lines[0].action_split_line()
        self.assertIn("already one unit", str(ctx.exception))

    async def test_an_untracked_line_splits_to_two_destinations(self):
        """A lot is the commonest reason two parts of a line differ, not the only one: sixty
        received, forty to one bin and twenty to another. `dest_location` is per line and
        editable, so with one line there was no way to say it."""
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        TransferLine = get_model("TransferLine")

        bin_a = await Location.create(name="LF Bin A", location_type="Storage", parent=self.stock_location)
        bin_b = await Location.create(name="LF Bin B", location_type="Storage", parent=self.stock_location)
        plain = await Product.create(name="Split Plain Product", track_inventory=True)
        variant = await ProductVariant.filter(product=plain).first()
        transfer, line = await self._receipt(variant, 60)

        Wizard = get_model("TransferLineSplitWizard")
        WizardLine = get_model("TransferLineSplitWizardLine")
        rows = [
            await WizardLine.new({"quantity": 40, "dest_location": bin_a}, init_mode=False, _skip_defaults=True),
            await WizardLine.new({"quantity": 20, "dest_location": bin_b}, init_mode=False, _skip_defaults=True),
        ]
        wizard = await Wizard.new({"line": line.id, "lines": rows}, init_mode=False)
        await wizard.action_split()

        lines = await TransferLine.filter(transfer=transfer).prefetch_related("dest_location").all()
        self.assertEqual(len(lines), 2)
        by_bin = {l.dest_location.name: l.planned_qty for l in lines}
        self.assertEqual(by_bin, {"LF Bin A": 40.0, "LF Bin B": 20.0})

    async def test_a_lot_receipt_opens_on_the_line_as_it_stands(self):
        _transfer, line = await self._receipt(self.variant, 10)

        Wizard = get_model("TransferLineSplitWizard")
        defaults = await Wizard._default_get({"active_id": line.id})

        self.assertFalse(defaults["reserves_stock"], "a receipt holds no stock")
        self.assertAlmostEqual(defaults["total_qty"], 10, places=2)
        # The whole quantity on the first row; the second is the part about to be split off.
        # ONE row, carrying the line exactly as it is. A second, empty row would be a guess
        # presented as data — a 0-unit part is nothing anyone wants, and it fails the
        # arithmetic the moment Split is pressed. Adding a part is the user's move.
        self.assertEqual([row.quantity for row in defaults["lines"]], [10.0])

    async def test_the_same_lot_name_twice_is_not_a_split(self):
        _transfer, line = await self._receipt(self.variant, 10)

        wizard = await self._wizard(line, [(None, 6, "RCV-DUP"), (None, 4, "RCV-DUP")])

        with self.assertRaises(UserError) as ctx:
            await wizard.action_split()
        self.assertIn("RCV-DUP", str(ctx.exception))

    async def test_a_receipt_part_may_be_left_unnamed(self):
        """The numbers are read off the cartons when the goods arrive — a split done in
        advance must not force names that nobody has yet."""
        transfer, line = await self._receipt(self.variant, 10)

        wizard = await self._wizard(line, [(None, 6, None), (None, 4, None)])
        await wizard.action_split()

        TransferLine = get_model("TransferLine")
        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 2)
        self.assertEqual(sorted(l.planned_qty for l in lines), [4.0, 6.0])
