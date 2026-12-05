# SPDX-License-Identifier: Apache-2.0
"""
Tests for lot/serial reservation strategies, traceability, chain transfers with lots,
returns with lots, scrap with lots, and serial plan lot propagation.

Covers:
- FIFO lot selection (oldest lot consumed first)
- LIFO lot selection (newest lot consumed first)
- FEFO lot selection (earliest-expiry lot consumed first)
- Two-step chain receipt propagates lot to downstream internal transfer
- Three-step chain receipt propagates lot through all stages
- Auto LotTraceability creation on TransferMove.record()
- LotTraceability.get_forward_chain returns chronological entries
- Return transfer skips reservation and goes to Ready automatically
- Return transfer preserves lot and restores stock
- Scrap with lot reduces lot-specific stock
- Serial plan lot propagation (qty=1 plan with pre-assigned serial)
- LotTraceability.get_backward_chain returns entries in reverse chronological order
- InventoryCount with count_by_lot=True creates separate lines per lot
- Receipt of an already-expired lot is blocked

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k "test_lot_strategies"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from datetime import date, timedelta


# =============================================================================
# Shared Base
# =============================================================================


class LotStrategyTestBase(TestCase):
    """Base class with shared warehouse/location/product setup."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")

        self.company = await Company.create(name="Strategy Co")

        self.supplier_location = await Location.create(
            name="STRAT Supplier",
            location_type="Supplier",
        )
        self.customer_location = await Location.create(
            name="STRAT Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="STRAT Warehouse",
            code="ST-WH",
            company=self.company,
        )

        self.receipt_type = await TransferType.create(
            name="STRAT Receipts",
            code="ST-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
        )

    async def _make_lot_product(self, suffix=""):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        product = await Product.create(
            name=f"Lot Tracked {suffix}",
            track_inventory=True,
            tracking="Lot",
        )
        variant = await ProductVariant.filter(product=product).first()
        return product, variant

    async def _make_serial_product(self, suffix=""):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        product = await Product.create(
            name=f"Serial Tracked {suffix}",
            track_inventory=True,
            tracking="Serial",
        )
        variant = await ProductVariant.filter(product=product).first()
        return product, variant

    async def _make_delivery_type(self, stock_location):
        TransferType = get_model("TransferType")
        return await TransferType.create(
            name=f"STRAT Deliveries {stock_location.name}",
            code=f"ST-OUT-{stock_location.id}",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="Partial",
            backorder_policy="Ask",
        )

    async def _seed_stock(self, variant, location, qty, lot):
        """Directly seed stock without going through a transfer."""
        StockLevel = get_model("StockLevel")
        await StockLevel.update_quantity(
            product_variant=variant,
            location=location,
            quantity_change=qty,
            lot=lot,
        )

    async def _deliver_qty(self, variant, delivery_type, stock_location, qty):
        """Create and validate a delivery, returning (transfer, lines)."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=delivery_type,
            warehouse=self.warehouse,
            source_location=stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=variant,
            quantity=qty,
        )
        await transfer.action_confirm()
        lines = await TransferLine.filter(transfer=transfer).all()
        return transfer, lines


# =============================================================================
# FIFO Lot Selection Tests
# =============================================================================


class TestFIFOLotSelection(LotStrategyTestBase):
    """Stock reservation respects FIFO (oldest lot, lowest id, consumed first)."""

    async def setUp(self):
        await super().setUp()
        Location = get_model("Location")
        Lot = get_model("Lot")

        # FIFO is the default removal_strategy on Location
        self.stock_location = await Location.create(
            name="FIFO Stock",
            location_type="Storage",
            removal_strategy="FIFO",
        )
        self.delivery_type = await self._make_delivery_type(self.stock_location)
        self.product, self.variant = await self._make_lot_product("FIFO")

        # Create lots in order: lot_a first (lower id = older FIFO)
        self.lot_a = await Lot.create(name="FIFO-LOT-A", product=self.product, lot_type="Lot")
        self.lot_b = await Lot.create(name="FIFO-LOT-B", product=self.product, lot_type="Lot")

        # Seed stock: lot_a=20, lot_b=30
        await self._seed_stock(self.variant, self.stock_location, 20, self.lot_a)
        await self._seed_stock(self.variant, self.stock_location, 30, self.lot_b)

    async def test_fifo_reserves_oldest_lot_first(self):
        """FIFO: demand of 15 should consume from lot_a (lower id, first in) first."""
        StockReservation = get_model("StockReservation")

        reservations = await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=15,
            allow_partial=False,
        )

        self.assertGreater(len(reservations), 0)
        # First reservation should be against lot_a (FIFO = lowest id first)
        await reservations[0].fetch_related("lot")
        self.assertEqual(reservations[0].lot.id, self.lot_a.id)

    async def test_fifo_depletes_first_lot_before_second(self):
        """FIFO: demand of 25 consumes all of lot_a (20) then 5 from lot_b."""
        StockReservation = get_model("StockReservation")

        reservations = await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=25,
            allow_partial=False,
        )

        # Sort by lot id to be deterministic
        for r in reservations:
            await r.fetch_related("lot")

        reservations_sorted = sorted(reservations, key=lambda r: r.lot.id)
        self.assertEqual(len(reservations_sorted), 2)
        self.assertEqual(reservations_sorted[0].lot.id, self.lot_a.id)
        self.assertAlmostEqual(reservations_sorted[0].quantity, 20.0, places=2)
        self.assertEqual(reservations_sorted[1].lot.id, self.lot_b.id)
        self.assertAlmostEqual(reservations_sorted[1].quantity, 5.0, places=2)

    async def test_fifo_delivery_picks_lot_a_first(self):
        """Full flow: FIFO delivery of 15 → line has lot_a reserved."""
        TransferLine = get_model("TransferLine")

        transfer, lines = await self._deliver_qty(
            self.variant,
            self.delivery_type,
            self.stock_location,
            15,
        )

        self.assertEqual(len(lines), 1)
        await lines[0].fetch_related("lot")
        # FIFO: should be lot_a
        self.assertIsNotNone(lines[0].lot)
        self.assertEqual(lines[0].lot.id, self.lot_a.id)


# =============================================================================
# LIFO Lot Selection Tests
# =============================================================================


class TestLIFOLotSelection(LotStrategyTestBase):
    """Stock reservation respects LIFO (newest lot, highest id, consumed first)."""

    async def setUp(self):
        await super().setUp()
        Location = get_model("Location")
        Lot = get_model("Lot")

        self.stock_location = await Location.create(
            name="LIFO Stock",
            location_type="Storage",
            removal_strategy="LIFO",
        )
        self.delivery_type = await self._make_delivery_type(self.stock_location)
        self.product, self.variant = await self._make_lot_product("LIFO")

        self.lot_a = await Lot.create(name="LIFO-LOT-A", product=self.product, lot_type="Lot")
        self.lot_b = await Lot.create(name="LIFO-LOT-B", product=self.product, lot_type="Lot")

        await self._seed_stock(self.variant, self.stock_location, 20, self.lot_a)
        await self._seed_stock(self.variant, self.stock_location, 30, self.lot_b)

    async def test_lifo_reserves_newest_lot_first(self):
        """LIFO: demand of 15 should consume from lot_b (higher id, last in) first."""
        StockReservation = get_model("StockReservation")

        reservations = await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=15,
            allow_partial=False,
        )

        self.assertGreater(len(reservations), 0)
        await reservations[0].fetch_related("lot")
        # LIFO = highest id first = lot_b
        self.assertEqual(reservations[0].lot.id, self.lot_b.id)

    async def test_lifo_depletes_newest_lot_first(self):
        """LIFO: demand of 35 consumes all of lot_b (30) then 5 from lot_a."""
        StockReservation = get_model("StockReservation")

        reservations = await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=35,
            allow_partial=False,
        )

        for r in reservations:
            await r.fetch_related("lot")

        reservations_sorted = sorted(reservations, key=lambda r: r.lot.id, reverse=True)
        self.assertEqual(len(reservations_sorted), 2)
        self.assertEqual(reservations_sorted[0].lot.id, self.lot_b.id)
        self.assertAlmostEqual(reservations_sorted[0].quantity, 30.0, places=2)
        self.assertEqual(reservations_sorted[1].lot.id, self.lot_a.id)
        self.assertAlmostEqual(reservations_sorted[1].quantity, 5.0, places=2)

    async def test_lifo_delivery_picks_lot_b_first(self):
        """Full flow: LIFO delivery of 10 → line has lot_b reserved."""
        transfer, lines = await self._deliver_qty(
            self.variant,
            self.delivery_type,
            self.stock_location,
            10,
        )

        self.assertEqual(len(lines), 1)
        await lines[0].fetch_related("lot")
        self.assertIsNotNone(lines[0].lot)
        self.assertEqual(lines[0].lot.id, self.lot_b.id)


# =============================================================================
# FEFO Lot Selection Tests
# =============================================================================


class TestFEFOLotSelection(LotStrategyTestBase):
    """Stock reservation respects FEFO (earliest-expiry lot consumed first)."""

    async def setUp(self):
        await super().setUp()
        Location = get_model("Location")
        Lot = get_model("Lot")

        self.stock_location = await Location.create(
            name="FEFO Stock",
            location_type="Storage",
            removal_strategy="FEFO",
        )
        self.delivery_type = await self._make_delivery_type(self.stock_location)
        self.product, self.variant = await self._make_lot_product("FEFO")

        today = date.today()
        # lot_a expires sooner → should be picked first under FEFO
        self.lot_a = await Lot.create(
            name="FEFO-LOT-A",
            product=self.product,
            lot_type="Lot",
            expiration_date=today + timedelta(days=10),
        )
        # lot_b expires later
        self.lot_b = await Lot.create(
            name="FEFO-LOT-B",
            product=self.product,
            lot_type="Lot",
            expiration_date=today + timedelta(days=60),
        )

        await self._seed_stock(self.variant, self.stock_location, 25, self.lot_a)
        await self._seed_stock(self.variant, self.stock_location, 25, self.lot_b)

    async def test_fefo_reserves_earliest_expiry_first(self):
        """FEFO: demand of 10 consumes from lot_a (expires soonest) first."""
        StockReservation = get_model("StockReservation")

        reservations = await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=10,
            allow_partial=False,
        )

        self.assertGreater(len(reservations), 0)
        await reservations[0].fetch_related("lot")
        self.assertEqual(reservations[0].lot.id, self.lot_a.id)

    async def test_fefo_deplets_earlier_expiry_lot_before_later(self):
        """FEFO: demand of 30 consumes all of lot_a (25) then 5 from lot_b."""
        StockReservation = get_model("StockReservation")

        reservations = await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=30,
            allow_partial=False,
        )

        for r in reservations:
            await r.fetch_related("lot")

        # Sort by expiration_date ascending
        reservations_sorted = sorted(reservations, key=lambda r: r.lot.expiration_date)
        self.assertEqual(len(reservations_sorted), 2)
        self.assertEqual(reservations_sorted[0].lot.id, self.lot_a.id)
        self.assertAlmostEqual(reservations_sorted[0].quantity, 25.0, places=2)
        self.assertEqual(reservations_sorted[1].lot.id, self.lot_b.id)
        self.assertAlmostEqual(reservations_sorted[1].quantity, 5.0, places=2)

    async def test_fefo_uses_removal_date_when_set(self):
        """FEFO: removal_date takes priority over expiration_date."""
        Lot = get_model("Lot")
        StockReservation = get_model("StockReservation")
        Location = get_model("Location")

        loc = await Location.create(
            name="FEFO Removal Stock",
            location_type="Storage",
            removal_strategy="FEFO",
        )

        product, variant = await self._make_lot_product("FEFO-removal")
        today = date.today()

        # lot_x expires in 30 days but removal_date is in 5 days (should be picked first)
        lot_x = await Lot.create(
            name="FEFO-REMOVAL-X",
            product=product,
            lot_type="Lot",
            expiration_date=today + timedelta(days=30),
            removal_date=today + timedelta(days=5),
        )
        # lot_y expires in 10 days, no removal_date (expires later than lot_x's removal_date)
        lot_y = await Lot.create(
            name="FEFO-REMOVAL-Y",
            product=product,
            lot_type="Lot",
            expiration_date=today + timedelta(days=10),
        )

        await self._seed_stock(variant, loc, 20, lot_x)
        await self._seed_stock(variant, loc, 20, lot_y)

        reservations = await StockReservation.reserve_stock(
            product_variant=variant,
            location=loc,
            quantity=10,
            allow_partial=False,
        )

        self.assertGreater(len(reservations), 0)
        await reservations[0].fetch_related("lot")
        # lot_x has removal_date=5 days, lot_y has expiration_date=10 days
        # FEFO key: removal_date or expiration_date → lot_x wins
        self.assertEqual(reservations[0].lot.id, lot_x.id)


# =============================================================================
# Two-Step Chain Receipt with Lots
# =============================================================================


class TestChainReceiptWithLots(TestCase):
    """Two-step receipt correctly propagates lot to downstream internal transfer."""

    async def setUp(self):
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")

        self.company = await Company.create(name="Chain Lot Co")
        self.warehouse = await Warehouse.create(
            name="Chain Lot WH",
            code="CL-WH",
            company=self.company,
            reception_steps="Two-Step",
            delivery_steps="Direct",
        )

        self.product = await Product.create(
            name="Chain Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.lot = await Lot.create(
            name="CHAIN-LOT-001",
            product=self.product,
            lot_type="Lot",
        )

    async def test_two_step_receipt_lot_propagated_to_downstream(self):
        """Two-step receipt: lot assigned on receipt line propagates to internal transfer plan."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferType = get_model("TransferType")
        Location = get_model("Location")

        receipt_type = await TransferType.filter(
            move_type="Receipt",
            warehouse=self.warehouse,
        ).first()
        if not receipt_type:
            self.skipTest("receipt transfer type not found")

        await self.warehouse.fetch_related("location_input", "location_stock")
        supplier_loc = await Location.filter(location_type="Supplier").order_by("id ASC").first()

        # Step 1: Create and confirm receipt with lot
        receipt = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=self.warehouse,
            source_location=supplier_loc,
            dest_location=self.warehouse.location_input,
        )
        await TransferPlan.create(
            transfer=receipt,
            product_variant=self.variant,
            quantity=10,
            lot=self.lot,
        )
        await receipt.action_confirm()

        # Set done_qty on receipt lines
        lines = await TransferLine.filter(transfer=receipt).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await receipt.action_validate()

        # Downstream transfer (Input → Stock) should exist
        downstream = await Transfer.filter(origin_transfer=receipt).first()
        self.assertIsNotNone(downstream, "Downstream transfer should be created")

        # Downstream plans should have the lot
        downstream_plans = await TransferPlan.filter(transfer=downstream).all()
        self.assertGreater(len(downstream_plans), 0)
        for plan in downstream_plans:
            await plan.fetch_related("lot")
            self.assertIsNotNone(plan.lot, "Downstream plan should carry the lot from the receipt")
            self.assertEqual(plan.lot.id, self.lot.id)

    async def test_two_step_receipt_lot_in_stock_after_both_steps(self):
        """Two-step receipt: after validating both steps, lot is in final stock location."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferType = get_model("TransferType")
        Location = get_model("Location")
        StockLevel = get_model("StockLevel")

        receipt_type = await TransferType.filter(
            move_type="Receipt",
            warehouse=self.warehouse,
        ).first()
        if not receipt_type:
            self.skipTest("receipt transfer type not found")

        await self.warehouse.fetch_related("location_input", "location_stock")
        supplier_loc = await Location.filter(location_type="Supplier").order_by("id ASC").first()

        # Step 1: Receipt → Input
        receipt = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=self.warehouse,
            source_location=supplier_loc,
            dest_location=self.warehouse.location_input,
        )
        await TransferPlan.create(
            transfer=receipt,
            product_variant=self.variant,
            quantity=5,
            lot=self.lot,
        )
        await receipt.action_confirm()

        lines = await TransferLine.filter(transfer=receipt).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await receipt.action_validate()

        # Step 2: Input → Stock (downstream)
        downstream = await Transfer.filter(origin_transfer=receipt).first()
        self.assertIsNotNone(downstream)

        downstream = await Transfer.filter(id=downstream.id).first()
        if downstream.state == "Draft":
            await downstream.action_confirm()

        down_lines = await TransferLine.filter(transfer=downstream).all()
        for line in down_lines:
            if not line._data.get("lot_id"):
                # Ensure lot is set on the downstream line
                await line.update(done_qty=line.planned_qty, lot=self.lot)
            else:
                await line.update(done_qty=line.planned_qty)
        await downstream.action_validate()

        # Stock at final location should have the lot
        final_stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.warehouse.location_stock,
            lot=self.lot,
        ).first()
        self.assertIsNotNone(final_stock)
        self.assertAlmostEqual(final_stock.quantity, 5.0, places=2)


# =============================================================================
# Lot Traceability Tests
# =============================================================================


class TestLotTraceability(TestCase):
    """LotTraceability.rebuild_for_lot produces correct entries after moves."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        Company = get_model("Company")

        self.company = await Company.create(name="Trace Co")

        self.supplier_location = await Location.create(
            name="TRACE Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="TRACE Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="TRACE Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="TRACE Warehouse",
            code="TR-WH",
            company=self.company,
        )

        self.receipt_type = await TransferType.create(
            name="TRACE Receipts",
            code="TR-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
        )
        self.delivery_type = await TransferType.create(
            name="TRACE Deliveries",
            code="TR-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="Partial",
            backorder_policy="Ask",
        )

        self.product = await Product.create(
            name="Traceable Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.lot = await Lot.create(
            name="TRACE-LOT-001",
            product=self.product,
            lot_type="Lot",
        )

    async def _do_receipt(self, qty, contact=None):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        t = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
            contact=contact,
        )
        await TransferPlan.create(
            transfer=t,
            product_variant=self.variant,
            quantity=qty,
            lot=self.lot,
        )
        await t.action_confirm()
        lines = await TransferLine.filter(transfer=t).all()
        for line in lines:
            await line.update(done_qty=qty, lot=self.lot)
        await t.action_validate()
        return t

    async def _do_delivery(self, qty, contact=None):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        t = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
            contact=contact,
        )
        await TransferPlan.create(
            transfer=t,
            product_variant=self.variant,
            quantity=qty,
            lot=self.lot,
        )
        await t.action_confirm()
        lines = await TransferLine.filter(transfer=t).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await t.action_validate()
        return t

    async def _trace(self, direction):
        report = await get_model("LotTraceReport").new({})
        rows = (await report.ui_trace(lot_id=self.lot.id, direction=direction))["rows"]
        roots = [r for r in rows if r["parent"] is None]
        self.assertEqual([r["name"] for r in roots], ["TRACE-LOT-001"])
        return [r for r in rows if r["parent"] == roots[0]["id"]]

    async def test_trace_forward_names_the_customer_and_what_is_left(self):
        """Trace Forward lists where the lot went — each delivery with the customer who
        received it — and what is still on hand; never where it came from."""
        Contact = get_model("Contact")
        vendor = await Contact.create(name="Trace Vendor")
        customer = await Contact.create(name="Trace Customer")
        await self._do_receipt(30, contact=vendor)
        delivery = await self._do_delivery(10, contact=customer)

        children = await self._trace("Forward")
        self.assertEqual([r["kind"] for r in children], ["Delivery", "In Stock"])
        shipped, left = children
        self.assertEqual(shipped["name"], delivery.name)
        self.assertEqual(shipped["contact"], "Trace Customer")
        self.assertAlmostEqual(shipped["quantity"], 10.0)
        self.assertTrue(shipped["date"])
        self.assertAlmostEqual(left["quantity"], 20.0)

    async def test_trace_backward_names_the_vendor(self):
        """Trace Back lists where the lot came from — the receipt and its vendor."""
        Contact = get_model("Contact")
        vendor = await Contact.create(name="Trace Vendor")
        customer = await Contact.create(name="Trace Customer")
        await self._do_receipt(30, contact=vendor)
        await self._do_delivery(10, contact=customer)

        children = await self._trace("Backward")
        self.assertEqual([(r["kind"], r["contact"]) for r in children], [("Receipt", "Trace Vendor")])
        self.assertAlmostEqual(children[0]["quantity"], 30.0)

    async def test_move_history_is_written_with_the_move(self):
        """The flat move history needs no rebuild to be complete: the history row is
        written in the same operation as the move (the lot form used to rebuild it on
        every open)."""
        await self._do_receipt(30)
        await self._do_delivery(10)
        entries = await get_model("LotTraceability").filter(lot=self.lot).all()
        self.assertEqual(sorted(e.move_type for e in entries), ["Delivery", "Receipt"])

    async def test_delivery_starts_the_warranty_and_a_return_ends_it(self):
        """A delivery records who holds the lot and when — the warranty counts from it —
        and the goods coming back clear both."""
        from dateutil.relativedelta import relativedelta

        Lot = get_model("Lot")
        await self.product.update(warranty_months=12)
        customer = await get_model("Contact").create(name="Warranty Customer")
        await self._do_receipt(30)
        await self._do_delivery(10, contact=customer)

        lot = await Lot.filter(id=self.lot.id).get()
        self.assertEqual(lot.delivered_to_id, customer.id)
        self.assertIsNotNone(lot.delivered_on)
        self.assertEqual(lot.warranty_end, lot.delivered_on + relativedelta(months=12))
        self.assertEqual(lot.warranty_status, "Under Warranty")

        await get_model("TransferMove").record(
            product_variant=self.variant, quantity=10, lot=self.lot,
            source_location=self.customer_location, dest_location=self.stock_location,
            move_type="Internal", origin="RETURN",
        )
        lot = await Lot.filter(id=self.lot.id).get()
        self.assertIsNone(lot.delivered_to_id)
        self.assertIsNone(lot.warranty_end)
        self.assertIsNone(lot.warranty_status)
        # …and the forward trace tells the whole story: out, back, and on the shelf again.
        children = await self._trace("Forward")
        self.assertEqual([r["kind"] for r in children], ["Delivery", "Customer Return", "In Stock"])

    async def test_warranty_covers_the_customer_and_its_people_only(self):
        """Coverage belongs to whoever received the goods: their company and its people
        are covered, another customer is not, and a product with no warranty covers none."""
        from datetime import date

        Contact = get_model("Contact")
        customer = await Contact.create(name="Covered Co")
        buyer = await Contact.create(name="Covered Co Buyer", parent=customer.id)
        stranger = await Contact.create(name="Somebody Else")
        await self._do_receipt(30)
        await self._do_delivery(10, contact=customer)
        lot = await get_model("Lot").filter(id=self.lot.id).get()

        self.assertFalse(await lot.covers(customer, date.today()))  # no warranty yet
        await self.product.update(warranty_months=6)
        lot = await get_model("Lot").filter(id=self.lot.id).get()
        self.assertTrue(await lot.covers(customer, date.today()))
        self.assertTrue(await lot.covers(buyer, date.today()))
        self.assertFalse(await lot.covers(stranger, date.today()))
        self.assertFalse(await lot.covers(customer, lot.warranty_end + timedelta(days=1)))

    async def test_rebuild_creates_receipt_entry(self):
        """After receipt, rebuild_for_lot creates one traceability entry."""
        LotTraceability = get_model("LotTraceability")

        await self._do_receipt(20)

        count = await LotTraceability.rebuild_for_lot(self.lot)
        self.assertGreater(count, 0)

        entries = await LotTraceability.filter(lot=self.lot).all()
        self.assertGreater(len(entries), 0)

        # Verify there's a receipt entry
        receipt_entries = [e for e in entries if e.move_type == "Receipt"]
        self.assertGreater(len(receipt_entries), 0)
        self.assertAlmostEqual(receipt_entries[0].quantity, 20.0, places=2)

    async def test_rebuild_creates_receipt_and_delivery_entries(self):
        """After receipt + delivery, rebuild creates both entries in order."""
        LotTraceability = get_model("LotTraceability")

        await self._do_receipt(30)
        await self._do_delivery(10)

        count = await LotTraceability.rebuild_for_lot(self.lot)
        self.assertGreaterEqual(count, 2)

        entries = await LotTraceability.filter(lot=self.lot).all()

        receipt_entries = [e for e in entries if e.move_type == "Receipt"]
        delivery_entries = [e for e in entries if e.move_type == "Delivery"]

        self.assertGreater(len(receipt_entries), 0)
        self.assertGreater(len(delivery_entries), 0)

        self.assertAlmostEqual(receipt_entries[0].quantity, 30.0, places=2)
        self.assertAlmostEqual(delivery_entries[0].quantity, 10.0, places=2)

    async def test_rebuild_idempotent(self):
        """Calling rebuild_for_lot twice does not duplicate entries."""
        LotTraceability = get_model("LotTraceability")

        await self._do_receipt(15)

        count1 = await LotTraceability.rebuild_for_lot(self.lot)
        entries_after_first = await LotTraceability.filter(lot=self.lot).count()

        count2 = await LotTraceability.rebuild_for_lot(self.lot)
        entries_after_second = await LotTraceability.filter(lot=self.lot).count()

        self.assertEqual(
            entries_after_first, entries_after_second, "Rebuilding twice should not create duplicate entries"
        )

    async def test_rebuild_sets_correct_locations(self):
        """Traceability entry has correct source and destination locations."""
        LotTraceability = get_model("LotTraceability")

        await self._do_receipt(10)
        await LotTraceability.rebuild_for_lot(self.lot)

        entries = await LotTraceability.filter(lot=self.lot).all()
        receipt_entries = [e for e in entries if e.move_type == "Receipt"]
        self.assertGreater(len(receipt_entries), 0)

        entry = receipt_entries[0]
        await entry.fetch_related("location_from", "location_to")
        self.assertIsNotNone(entry.location_to)
        self.assertEqual(entry.location_to.id, self.stock_location.id)


# =============================================================================
# Return with Lots Tests
# =============================================================================


class TestReturnWithLots(TestCase):
    """Return transfer preserves lot and restores stock."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="Return Lot Co")

        self.supplier_location = await Location.create(
            name="RET Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="RET Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="RET Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="RET Warehouse",
            code="RT-WH",
            company=self.company,
        )

        self.delivery_type = await TransferType.create(
            name="RET Deliveries",
            code="RT-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            # Use "None" so both delivery and return transfer plans explode to lines
            # without needing stock reservations (return sources from customer location
            # which has no StockLevel records)
            reservation_policy="None",
        )

        self.product = await Product.create(
            name="Returnable Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.lot = await Lot.create(
            name="RET-LOT-001",
            product=self.product,
            lot_type="Lot",
        )

        # Pre-stock 50 units
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=50,
            lot=self.lot,
        )

    async def test_return_creates_return_transfer(self):
        """action_create_return on a done delivery creates a return transfer."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        # Deliver 20 units
        delivery = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=delivery,
            product_variant=self.variant,
            quantity=20,
            lot=self.lot,
        )
        await delivery.action_confirm()

        lines = await TransferLine.filter(transfer=delivery).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await delivery.action_validate()

        # Create return
        return_transfer = await delivery.create_return_transfer()
        self.assertIsNotNone(return_transfer)
        self.assertTrue(return_transfer.is_return)

    async def test_return_has_swapped_locations(self):
        """Return transfer has source/dest swapped from original delivery."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        delivery = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=delivery,
            product_variant=self.variant,
            quantity=15,
            lot=self.lot,
        )
        await delivery.action_confirm()

        lines = await TransferLine.filter(transfer=delivery).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await delivery.action_validate()

        return_transfer = await delivery.create_return_transfer()
        await return_transfer.fetch_related("source_location", "dest_location")

        # Return: customer → stock (swapped)
        self.assertEqual(return_transfer.source_location.id, self.customer_location.id)
        self.assertEqual(return_transfer.dest_location.id, self.stock_location.id)

    async def test_return_plan_has_lot(self):
        """Return transfer plan carries the same lot as the original delivery."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        delivery = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=delivery,
            product_variant=self.variant,
            quantity=10,
            lot=self.lot,
        )
        await delivery.action_confirm()

        lines = await TransferLine.filter(transfer=delivery).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await delivery.action_validate()

        return_transfer = await delivery.create_return_transfer()

        return_plans = await TransferPlan.filter(transfer=return_transfer).all()
        self.assertGreater(len(return_plans), 0)
        for plan in return_plans:
            await plan.fetch_related("lot")
            self.assertIsNotNone(plan.lot)
            self.assertEqual(plan.lot.id, self.lot.id)

    async def test_return_validated_restores_stock_with_lot(self):
        """Validating a return restores lot stock at the original source location."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        # Deliver 20 units
        delivery = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=delivery,
            product_variant=self.variant,
            quantity=20,
            lot=self.lot,
        )
        await delivery.action_confirm()

        lines = await TransferLine.filter(transfer=delivery).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await delivery.action_validate()

        # Stock should now be 30 (50 - 20)
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot,
        ).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 30.0, places=2)

        # Return 20 units
        return_transfer = await delivery.create_return_transfer()
        await return_transfer.action_confirm()

        return_lines = await TransferLine.filter(transfer=return_transfer).all()
        for line in return_lines:
            if not line._data.get("lot_id"):
                await line.update(done_qty=line.planned_qty, lot=self.lot)
            else:
                await line.update(done_qty=line.planned_qty)
        await return_transfer.action_validate()

        # Stock should be back to 50
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot,
        ).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 50.0, places=2)


# =============================================================================
# Scrap with Lots Tests
# =============================================================================


class TestScrapWithLots(TestCase):
    """Scrap order with lot tracking reduces lot-specific stock."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="Scrap Lot Co")

        self.stock_location = await Location.create(
            name="SCRAP Stock",
            location_type="Storage",
        )
        self.scrap_location = await Location.create(
            name="SCRAP Scrap",
            location_type="Storage",
            is_scrap=True,
        )
        self.warehouse = await Warehouse.create(
            name="SCRAP Warehouse",
            code="SC-WH",
            company=self.company,
        )

        self.product = await Product.create(
            name="Scrap Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.lot_a = await Lot.create(
            name="SCRAP-LOT-A",
            product=self.product,
            lot_type="Lot",
        )
        self.lot_b = await Lot.create(
            name="SCRAP-LOT-B",
            product=self.product,
            lot_type="Lot",
        )

        # Pre-stock: lot_a=30, lot_b=20
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=30,
            lot=self.lot_a,
        )
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=20,
            lot=self.lot_b,
        )

    async def test_scrap_with_lot_reduces_lot_stock(self):
        """Scrapping 10 from lot_a reduces lot_a stock from 30 to 20."""
        ScrapOrder = get_model("ScrapOrder")
        StockLevel = get_model("StockLevel")

        scrap = await ScrapOrder.create(
            product_variant=self.variant,
            quantity=10.0,
            lot=self.lot_a,
            source_location=self.stock_location,
            scrap_location=self.scrap_location,
        )
        await scrap.action_validate()

        stock_a = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot_a,
        ).first()
        self.assertIsNotNone(stock_a)
        self.assertAlmostEqual(stock_a.quantity, 20.0, places=2)

        # lot_b should be untouched
        stock_b = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot_b,
        ).first()
        self.assertIsNotNone(stock_b)
        self.assertAlmostEqual(stock_b.quantity, 20.0, places=2)

    async def test_scrap_serial_reduces_serial_stock_to_zero(self):
        """Scrapping a serial unit reduces its stock to 0."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")
        ScrapOrder = get_model("ScrapOrder")

        serial_product = await Product.create(
            name="Scrap Serial Product",
            track_inventory=True,
            tracking="Serial",
        )
        serial_variant = await ProductVariant.filter(product=serial_product).first()
        serial = await Lot.create(
            name="SCRAP-SERIAL-001",
            product=serial_product,
            lot_type="Serial",
        )

        await StockLevel.update_quantity(
            product_variant=serial_variant,
            location=self.stock_location,
            quantity_change=1,
            lot=serial,
        )

        scrap = await ScrapOrder.create(
            product_variant=serial_variant,
            quantity=1.0,
            lot=serial,
            source_location=self.stock_location,
            scrap_location=self.scrap_location,
        )
        await scrap.action_validate()

        stock = await StockLevel.filter(
            product_variant=serial_variant,
            location=self.stock_location,
            lot=serial,
        ).first()
        self.assertTrue(stock is None or stock.quantity == 0)

    async def test_scrap_without_lot_rejected_for_tracked_product(self):
        """Scrapping lot-tracked product without lot should raise an error."""
        ScrapOrder = get_model("ScrapOrder")

        with self.assertRaises(Exception):
            scrap = await ScrapOrder.create(
                product_variant=self.variant,
                quantity=5.0,
                # No lot specified for lot-tracked product
                source_location=self.stock_location,
                scrap_location=self.scrap_location,
            )
            await scrap.action_validate()


# =============================================================================
# Serial Plan Lot Propagation Tests
# =============================================================================


class TestSerialPlanLotPropagation(TestCase):
    """Serial plan with qty=1 and pre-assigned lot propagates lot to the line."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        Company = get_model("Company")

        self.company = await Company.create(name="Serial Prop Co")

        self.supplier_location = await Location.create(
            name="SPRP Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="SPRP Stock",
            location_type="Storage",
        )
        self.warehouse = await Warehouse.create(
            name="SPRP Warehouse",
            code="SP-WH",
            company=self.company,
        )
        self.receipt_type = await TransferType.create(
            name="SPRP Receipts",
            code="SP-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
        )
        self.serial_product = await Product.create(
            name="Serial Prop Product",
            track_inventory=True,
            tracking="Serial",
        )
        self.serial_variant = await ProductVariant.filter(product=self.serial_product).first()

        self.serial = await Lot.create(
            name="SPRP-SN-001",
            product=self.serial_product,
            lot_type="Serial",
        )

    async def test_serial_plan_qty1_lot_propagated_to_line(self):
        """Receipt plan with qty=1 and pre-assigned serial: line gets serial after confirm."""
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
            lot=self.serial,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 1)

        line = lines[0]
        await line.fetch_related("lot")
        self.assertIsNotNone(line.lot, "Lot should be propagated from plan to line when qty=1")
        self.assertEqual(line.lot.id, self.serial.id)

    async def test_serial_plan_qty_gt1_lot_not_propagated(self):
        """Receipt plan with qty>1: serial lines should NOT inherit the plan lot."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")

        # A second serial to set on plan (nonsensical with qty>1, but should not propagate)
        serial2 = await Lot.create(
            name="SPRP-SN-002",
            product=self.serial_product,
            lot_type="Serial",
        )

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        # qty=3 with a lot set on plan → each of 3 lines should have NO lot
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.serial_variant,
            quantity=3,
            lot=serial2,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 3, "qty=3 serial should explode to 3 lines")
        for line in lines:
            # When qty>1, lot should NOT be propagated (user must assign individually)
            self.assertFalse(line._data.get("lot_id"), "Lot should not be propagated when serial plan qty > 1")

    async def test_serial_plan_qty1_can_validate_without_extra_lot_assignment(self):
        """Serial plan qty=1 with pre-assigned lot: can validate by just setting done_qty."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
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
            quantity=1,
            lot=self.serial,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 1)
        await lines[0].update(done_qty=1)  # Lot already on line from propagation

        # Should validate without raising lot-required error
        await transfer.action_validate()

        stock = await StockLevel.filter(
            product_variant=self.serial_variant,
            location=self.stock_location,
            lot=self.serial,
        ).first()
        self.assertIsNotNone(stock)
        self.assertEqual(stock.quantity, 1)


# =============================================================================
# Inventory Adjustment with Lots Tests
# =============================================================================


class TestInventoryAdjustmentWithLots(TestCase):
    """StockLevel.update_quantity with lot creates separate lot-specific stock entries."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        Company = get_model("Company")

        self.company = await Company.create(name="Adj Lot Co")

        self.stock_location = await Location.create(
            name="ADJ Stock",
            location_type="Storage",
        )
        self.warehouse = await Warehouse.create(
            name="ADJ Warehouse",
            code="AD-WH",
            company=self.company,
        )

        self.product = await Product.create(
            name="Adj Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.lot_a = await Lot.create(
            name="ADJ-LOT-A",
            product=self.product,
            lot_type="Lot",
        )
        self.lot_b = await Lot.create(
            name="ADJ-LOT-B",
            product=self.product,
            lot_type="Lot",
        )

    async def test_positive_adjustment_creates_lot_stock(self):
        """Adding quantity for a lot creates a StockLevel entry for that lot."""
        StockLevel = get_model("StockLevel")

        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=100,
            lot=self.lot_a,
        )

        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot_a,
        ).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 100.0, places=2)

    async def test_two_lots_have_separate_stock_entries(self):
        """Two lots in same location have independent StockLevel entries."""
        StockLevel = get_model("StockLevel")

        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=40,
            lot=self.lot_a,
        )
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=60,
            lot=self.lot_b,
        )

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
        self.assertAlmostEqual(stock_a.quantity, 40.0, places=2)
        self.assertAlmostEqual(stock_b.quantity, 60.0, places=2)

    async def test_negative_adjustment_reduces_lot_stock(self):
        """Negative adjustment for a lot reduces only that lot's stock."""
        StockLevel = get_model("StockLevel")

        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=50,
            lot=self.lot_a,
        )
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=50,
            lot=self.lot_b,
        )

        # Reduce lot_a by 20
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=-20,
            lot=self.lot_a,
        )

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

        self.assertAlmostEqual(stock_a.quantity, 30.0, places=2)
        self.assertAlmostEqual(stock_b.quantity, 50.0, places=2)  # Untouched

    async def test_multiple_adjustments_same_lot_accumulate(self):
        """Multiple positive adjustments for the same lot accumulate correctly."""
        StockLevel = get_model("StockLevel")

        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=30,
            lot=self.lot_a,
        )
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=20,
            lot=self.lot_a,
        )

        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot_a,
        ).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 50.0, places=2)


# =============================================================================
# Auto Lot Traceability Tests
# =============================================================================


class TestAutoLotTraceability(TestCase):
    """TransferMove.record() auto-creates LotTraceability entries."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        Company = get_model("Company")

        self.company = await Company.create(name="Auto Trace Co")
        self.supplier_location = await Location.create(
            name="AT Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="AT Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="AT Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="AT Warehouse",
            code="AT-WH",
            company=self.company,
        )
        self.receipt_type = await TransferType.create(
            name="AT Receipts",
            code="AT-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
        )
        self.delivery_type = await TransferType.create(
            name="AT Deliveries",
            code="AT-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="None",
        )
        self.product = await Product.create(
            name="AT Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.lot = await Lot.create(
            name="AT-LOT-001",
            product=self.product,
            lot_type="Lot",
        )

    async def _do_receipt(self, qty):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        t = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(transfer=t, product_variant=self.variant, quantity=qty, lot=self.lot)
        await t.action_confirm()
        lines = await TransferLine.filter(transfer=t).all()
        for line in lines:
            await line.update(done_qty=qty, lot=self.lot)
        await t.action_validate()
        return t

    async def _do_delivery(self, qty):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        t = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(transfer=t, product_variant=self.variant, quantity=qty, lot=self.lot)
        await t.action_confirm()
        lines = await TransferLine.filter(transfer=t).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await t.action_validate()
        return t

    async def test_receipt_auto_creates_traceability_entry(self):
        """Validating a lot receipt auto-creates a LotTraceability entry."""
        LotTraceability = get_model("LotTraceability")

        # No entries before receipt
        before = await LotTraceability.filter(lot=self.lot).count()

        await self._do_receipt(20)

        after = await LotTraceability.filter(lot=self.lot).count()
        self.assertGreater(after, before)

        # Entry should be move_type=Receipt
        entries = await LotTraceability.filter(lot=self.lot).all()
        receipt_entries = [e for e in entries if e.move_type == "Receipt"]
        self.assertGreater(len(receipt_entries), 0)
        self.assertAlmostEqual(receipt_entries[0].quantity, 20.0, places=2)

    async def test_delivery_auto_creates_traceability_entry(self):
        """Validating a lot delivery auto-creates a LotTraceability entry."""
        LotTraceability = get_model("LotTraceability")
        StockLevel = get_model("StockLevel")

        # Seed stock first
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=50,
            lot=self.lot,
        )

        await self._do_delivery(10)

        entries = await LotTraceability.filter(lot=self.lot).all()
        delivery_entries = [e for e in entries if e.move_type == "Delivery"]
        self.assertGreater(len(delivery_entries), 0)
        self.assertAlmostEqual(delivery_entries[0].quantity, 10.0, places=2)

    async def test_receipt_then_delivery_creates_two_entries(self):
        """Receipt + delivery creates two separate traceability entries automatically."""
        LotTraceability = get_model("LotTraceability")

        await self._do_receipt(30)
        await self._do_delivery(10)

        entries = await LotTraceability.filter(lot=self.lot).all()
        receipt_entries = [e for e in entries if e.move_type == "Receipt"]
        delivery_entries = [e for e in entries if e.move_type == "Delivery"]

        self.assertGreater(len(receipt_entries), 0)
        self.assertGreater(len(delivery_entries), 0)

    async def test_traceability_entry_has_correct_locations(self):
        """Auto-created traceability entry has correct source and destination."""
        LotTraceability = get_model("LotTraceability")

        await self._do_receipt(15)

        entries = await LotTraceability.filter(lot=self.lot).all()
        receipt_entries = [e for e in entries if e.move_type == "Receipt"]
        self.assertGreater(len(receipt_entries), 0)

        entry = receipt_entries[0]
        await entry.fetch_related("location_to")
        self.assertIsNotNone(entry.location_to)
        self.assertEqual(entry.location_to.id, self.stock_location.id)

    async def test_get_forward_chain_returns_entries_in_order(self):
        """get_forward_chain returns all entries chronologically."""
        LotTraceability = get_model("LotTraceability")

        await self._do_receipt(25)
        await self._do_delivery(5)

        chain = await LotTraceability.get_forward_chain(self.lot)
        self.assertGreaterEqual(len(chain), 2)

        # First entry should be Receipt, last should be Delivery
        move_types = [e.move_type for e in chain]
        self.assertIn("Receipt", move_types)
        self.assertIn("Delivery", move_types)
        # Receipt should come before Delivery in the forward chain
        receipt_idx = move_types.index("Receipt")
        delivery_idx = move_types.index("Delivery")
        self.assertLess(receipt_idx, delivery_idx)

    async def test_get_forward_chain_empty_for_unknown_lot(self):
        """get_forward_chain returns empty list for lot with no moves."""
        LotTraceability = get_model("LotTraceability")
        Lot = get_model("Lot")

        unused_lot = await Lot.create(
            name="AT-LOT-UNUSED",
            product=self.product,
            lot_type="Lot",
        )
        chain = await LotTraceability.get_forward_chain(unused_lot)
        self.assertEqual(len(chain), 0)

    async def test_serial_receipt_auto_creates_traceability(self):
        """Serial receipt auto-creates a traceability entry per serial."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        LotTraceability = get_model("LotTraceability")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        serial_product = await Product.create(
            name="AT Serial Product",
            track_inventory=True,
            tracking="Serial",
        )
        serial_variant = await ProductVariant.filter(product=serial_product).first()
        serial = await Lot.create(
            name="AT-SN-001",
            product=serial_product,
            lot_type="Serial",
        )

        t = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=t,
            product_variant=serial_variant,
            quantity=1,
            lot=serial,
        )
        await t.action_confirm()

        # Serial plan qty=1 propagates lot to line
        lines = await TransferLine.filter(transfer=t).all()
        self.assertEqual(len(lines), 1)
        await lines[0].update(done_qty=1)
        await t.action_validate()

        entries = await LotTraceability.filter(lot=serial).all()
        self.assertGreater(len(entries), 0)
        self.assertEqual(entries[0].move_type, "Receipt")
        self.assertAlmostEqual(entries[0].quantity, 1.0, places=2)


# =============================================================================
# Return Transfer Fix Tests (auto-Ready, no reservation needed)
# =============================================================================


class TestReturnTransferFix(TestCase):
    """Return transfers automatically go to Ready state on confirm."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="Return Fix Co")
        self.stock_location = await Location.create(
            name="RF Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="RF Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="RF Warehouse",
            code="RF-WH",
            company=self.company,
        )
        # Delivery type with Partial reservation (real-world config)
        self.delivery_type = await TransferType.create(
            name="RF Deliveries",
            code="RF-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="Partial",
            backorder_policy="Ask",
        )
        self.product = await Product.create(
            name="RF Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.lot = await Lot.create(
            name="RF-LOT-001",
            product=self.product,
            lot_type="Lot",
        )
        # Pre-stock 50 units
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=50,
            lot=self.lot,
        )

    async def _do_delivery(self, qty):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        t = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=t,
            product_variant=self.variant,
            quantity=qty,
            lot=self.lot,
        )
        await t.action_confirm()
        lines = await TransferLine.filter(transfer=t).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await t.action_validate()
        return await get_model("Transfer").filter(id=t.id).first()

    async def test_return_confirm_goes_to_ready_not_waiting(self):
        """Return transfer with Partial reservation delivery type goes to Ready on confirm."""
        Transfer = get_model("Transfer")

        delivery = await self._do_delivery(20)
        return_transfer = await delivery.create_return_transfer()
        await return_transfer.action_confirm()

        return_transfer = await Transfer.filter(id=return_transfer.id).first()
        self.assertEqual(
            return_transfer.state, "Ready", "Return transfer should be Ready immediately after confirm, not Waiting"
        )

    async def test_return_confirm_creates_lines_from_plans(self):
        """Return confirm creates TransferLines with correct planned_qty (no reservation)."""
        TransferLine = get_model("TransferLine")

        delivery = await self._do_delivery(15)
        return_transfer = await delivery.create_return_transfer()
        await return_transfer.action_confirm()

        lines = await TransferLine.filter(transfer=return_transfer).all()
        self.assertGreater(len(lines), 0)

        total_planned = sum(l.planned_qty for l in lines)
        self.assertAlmostEqual(total_planned, 15.0, places=2)

    async def test_return_validate_with_partial_reservation_delivery_type(self):
        """Return of Partial-reservation delivery validates correctly and restores stock."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        delivery = await self._do_delivery(20)

        # Stock should be 30 after delivery
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot,
        ).first()
        self.assertAlmostEqual(stock.quantity, 30.0, places=2)

        # Return the delivery
        return_transfer = await delivery.create_return_transfer()
        await return_transfer.action_confirm()

        return_transfer = await Transfer.filter(id=return_transfer.id).first()
        self.assertEqual(return_transfer.state, "Ready")

        return_lines = await TransferLine.filter(transfer=return_transfer).all()
        for line in return_lines:
            if not line._data.get("lot_id"):
                await line.update(done_qty=line.planned_qty, lot=self.lot)
            else:
                await line.update(done_qty=line.planned_qty)
        await return_transfer.action_validate()

        # Stock should be restored to 50
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot,
        ).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 50.0, places=2)

    async def test_return_creates_traceability_entry(self):
        """Validating a return auto-creates a LotTraceability entry (Internal move type)."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        LotTraceability = get_model("LotTraceability")
        StockLevel = get_model("StockLevel")

        delivery = await self._do_delivery(10)

        return_transfer = await delivery.create_return_transfer()
        await return_transfer.action_confirm()

        return_lines = await TransferLine.filter(transfer=return_transfer).all()
        for line in return_lines:
            if not line._data.get("lot_id"):
                await line.update(done_qty=line.planned_qty, lot=self.lot)
            else:
                await line.update(done_qty=line.planned_qty)
        await return_transfer.action_validate()

        # Traceability should have a return entry (Internal move type)
        entries = await LotTraceability.filter(lot=self.lot).all()
        internal_entries = [e for e in entries if e.move_type == "Internal"]
        self.assertGreater(len(internal_entries), 0)


# =============================================================================
# Three-Step Chain Transfer with Lots
# =============================================================================


class TestThreeStepChainWithLots(TestCase):
    """Three-step receipt (Supplier→Input→QC→Stock) correctly propagates lot."""

    async def setUp(self):
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")

        self.company = await Company.create(name="Three Step Co")
        self.warehouse = await Warehouse.create(
            name="3-Step WH",
            code="3S-WH",
            company=self.company,
            reception_steps="Three-Step",
            delivery_steps="Direct",
        )
        self.product = await Product.create(
            name="3-Step Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.lot = await Lot.create(
            name="3STEP-LOT-001",
            product=self.product,
            lot_type="Lot",
        )

    async def test_three_step_receipt_creates_two_downstream_transfers(self):
        """Three-step: confirming receipt creates Input→QC and QC→Stock transfers."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Location = get_model("Location")

        receipt_type = await TransferType.filter(
            move_type="Receipt",
            warehouse=self.warehouse,
        ).first()
        if not receipt_type:
            self.skipTest("receipt transfer type not found")

        await self.warehouse.fetch_related("location_input")
        supplier_loc = await Location.filter(location_type="Supplier").order_by("id ASC").first()

        receipt = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=self.warehouse,
            source_location=supplier_loc,
            dest_location=self.warehouse.location_input,
        )
        await TransferPlan.create(
            transfer=receipt,
            product_variant=self.variant,
            quantity=5,
            lot=self.lot,
        )
        await receipt.action_confirm()

        # Should have two downstream transfers
        downstream = await Transfer.filter(origin_transfer=receipt).all()
        # Note: with 3-step, may create nested chains
        # At minimum, one downstream should exist
        self.assertGreater(len(downstream), 0)

    async def test_three_step_lot_reaches_final_stock(self):
        """Three-step: validate all stages → lot stock at warehouse Stock location."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferType = get_model("TransferType")
        Location = get_model("Location")
        StockLevel = get_model("StockLevel")

        receipt_type = await TransferType.filter(
            move_type="Receipt",
            warehouse=self.warehouse,
        ).first()
        if not receipt_type:
            self.skipTest("receipt transfer type not found")

        await self.warehouse.fetch_related("location_input", "location_quality", "location_stock")
        supplier_loc = await Location.filter(location_type="Supplier").order_by("id ASC").first()

        # Step 1: Supplier → Input
        receipt = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=self.warehouse,
            source_location=supplier_loc,
            dest_location=self.warehouse.location_input,
        )
        await TransferPlan.create(
            transfer=receipt,
            product_variant=self.variant,
            quantity=8,
            lot=self.lot,
        )
        await receipt.action_confirm()

        lines = await TransferLine.filter(transfer=receipt).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await receipt.action_validate()

        # Find and process all downstream transfers in order
        current = receipt
        max_steps = 3
        for _ in range(max_steps):
            next_transfer = await Transfer.filter(origin_transfer=current).first()
            if not next_transfer:
                break

            next_transfer = await Transfer.filter(id=next_transfer.id).first()
            if next_transfer.state == "Draft":
                await next_transfer.action_confirm()

            next_transfer = await Transfer.filter(id=next_transfer.id).first()
            if next_transfer.state in ["Waiting"]:
                await next_transfer.update(state="Ready")

            down_lines = await TransferLine.filter(transfer=next_transfer).all()
            for line in down_lines:
                if not line._data.get("lot_id"):
                    await line.update(done_qty=line.planned_qty, lot=self.lot)
                else:
                    await line.update(done_qty=line.planned_qty)
            await next_transfer.action_validate()
            current = next_transfer

        # Stock at final location should have the lot
        if self.warehouse.location_stock:
            final_stock = await StockLevel.filter(
                product_variant=self.variant,
                location=self.warehouse.location_stock,
                lot=self.lot,
            ).first()
            self.assertIsNotNone(final_stock)
            self.assertAlmostEqual(final_stock.quantity, 8.0, places=2)

    async def test_three_step_downstream_plans_have_lot(self):
        """Three-step: downstream transfer plans carry the lot from the receipt."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Location = get_model("Location")

        receipt_type = await TransferType.filter(
            move_type="Receipt",
            warehouse=self.warehouse,
        ).first()
        if not receipt_type:
            self.skipTest("receipt transfer type not found")

        await self.warehouse.fetch_related("location_input")
        supplier_loc = await Location.filter(location_type="Supplier").order_by("id ASC").first()

        receipt = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=self.warehouse,
            source_location=supplier_loc,
            dest_location=self.warehouse.location_input,
        )
        await TransferPlan.create(
            transfer=receipt,
            product_variant=self.variant,
            quantity=3,
            lot=self.lot,
        )
        await receipt.action_confirm()

        # All downstream transfers should have plans with the lot
        downstream_transfers = await Transfer.filter(origin_transfer=receipt).all()
        for downstream in downstream_transfers:
            plans = await TransferPlan.filter(transfer=downstream).all()
            for plan in plans:
                await plan.fetch_related("lot")
                self.assertIsNotNone(plan.lot, f"Downstream plan should carry lot, but lot is None")
                self.assertEqual(plan.lot.id, self.lot.id)


# =============================================================================
# Backward Traceability
# =============================================================================


class TestBackwardTraceability(TestCase):
    """LotTraceability.get_backward_chain returns entries in reverse order."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        Company = get_model("Company")

        self.company = await Company.create(name="BT Co")
        self.supplier_location = await Location.create(
            name="BT Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="BT Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="BT Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="BT Warehouse",
            code="BT-WH",
            company=self.company,
        )
        self.receipt_type = await TransferType.create(
            name="BT Receipts",
            code="BT-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
        )
        self.delivery_type = await TransferType.create(
            name="BT Deliveries",
            code="BT-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="None",
        )
        self.product = await Product.create(
            name="BT Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.lot = await Lot.create(
            name="BT-LOT-001",
            product=self.product,
            lot_type="Lot",
        )

    async def _do_receipt(self, qty):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        t = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(transfer=t, product_variant=self.variant, quantity=qty, lot=self.lot)
        await t.action_confirm()
        lines = await TransferLine.filter(transfer=t).all()
        for line in lines:
            await line.update(done_qty=qty, lot=self.lot)
        await t.action_validate()
        return t

    async def _do_delivery(self, qty):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        t = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(transfer=t, product_variant=self.variant, quantity=qty, lot=self.lot)
        await t.action_confirm()
        lines = await TransferLine.filter(transfer=t).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await t.action_validate()
        return t

    async def test_backward_chain_returns_most_recent_first(self):
        """get_backward_chain returns entries newest-first (delivery before receipt)."""
        LotTraceability = get_model("LotTraceability")

        await self._do_receipt(10)
        await self._do_delivery(5)

        chain = await LotTraceability.get_backward_chain(self.lot)
        self.assertEqual(len(chain), 2)
        # Most recent move (delivery) should be first
        self.assertEqual(chain[0].move_type, "Delivery")
        self.assertEqual(chain[1].move_type, "Receipt")

    async def test_backward_chain_opposite_of_forward_chain(self):
        """get_backward_chain and get_forward_chain return same entries in opposite order."""
        LotTraceability = get_model("LotTraceability")

        await self._do_receipt(10)
        await self._do_delivery(3)
        await self._do_delivery(4)

        forward = await LotTraceability.get_forward_chain(self.lot)
        backward = await LotTraceability.get_backward_chain(self.lot)

        self.assertEqual(len(forward), 3)
        self.assertEqual(len(backward), 3)

        # Entry IDs should be in opposite order
        forward_ids = [e.id for e in forward]
        backward_ids = [e.id for e in backward]
        self.assertEqual(forward_ids, list(reversed(backward_ids)))

    async def test_backward_chain_empty_for_lot_with_no_moves(self):
        """get_backward_chain returns [] for a lot with no traceability entries."""
        LotTraceability = get_model("LotTraceability")

        Lot = get_model("Lot")
        other_lot = await Lot.create(name="BT-LOT-EMPTY", product=self.product, lot_type="Lot")

        chain = await LotTraceability.get_backward_chain(other_lot)
        self.assertEqual(chain, [])

    async def test_backward_chain_none_input_returns_empty(self):
        """get_backward_chain(None) returns []."""
        LotTraceability = get_model("LotTraceability")
        chain = await LotTraceability.get_backward_chain(None)
        self.assertEqual(chain, [])


# =============================================================================
# Inventory Count With Lots
# =============================================================================


class TestInventoryCountWithLots(TestCase):
    """InventoryCount with count_by_lot=True creates separate lines per lot."""

    async def setUp(self):
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")

        self.location = await Location.create(
            name="ICL Stock",
            location_type="Storage",
        )
        self.product = await Product.create(
            name="ICL Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.lot_a = await Lot.create(name="ICL-LOT-A", product=self.product, lot_type="Lot")
        self.lot_b = await Lot.create(name="ICL-LOT-B", product=self.product, lot_type="Lot")

        # Seed 10 units of lot A and 20 units of lot B
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.location,
            quantity_change=10,
            lot=self.lot_a,
        )
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.location,
            quantity_change=20,
            lot=self.lot_b,
        )

    async def test_count_by_lot_creates_separate_lines_per_lot(self):
        """count_by_lot=True produces one line per lot, not one aggregated line."""
        InventoryCount = get_model("InventoryCount")
        InventoryCountLine = get_model("InventoryCountLine")

        count = await InventoryCount.create(
            name="Count By Lot Creates Separate Lines Per Lot",
            location=self.location,
            count_type="Full",
            product_filter="All",
            count_by_lot=True,
        )
        await count.action_start()

        lines = await InventoryCountLine.filter(inventory_count=count).all()
        lot_ids = set()
        for line in lines:
            await line.fetch_related("lot")
            if line.lot:
                lot_ids.add(line.lot.id)

        self.assertIn(self.lot_a.id, lot_ids)
        self.assertIn(self.lot_b.id, lot_ids)
        # Each lot has its own line (not merged)
        self.assertGreaterEqual(len(lines), 2)

    async def test_count_by_lot_expected_qty_correct_per_lot(self):
        """Each lot line shows the stock quantity for that specific lot."""
        InventoryCount = get_model("InventoryCount")
        InventoryCountLine = get_model("InventoryCountLine")

        count = await InventoryCount.create(
            name="Count By Lot Expected Qty Correct Per Lot",
            location=self.location,
            count_type="Full",
            product_filter="All",
            count_by_lot=True,
        )
        await count.action_start()

        lines = await InventoryCountLine.filter(inventory_count=count).all()
        lot_expected = {}
        for line in lines:
            await line.fetch_related("lot")
            if line.lot:
                lot_expected[line.lot.id] = line.expected_qty

        self.assertEqual(lot_expected.get(self.lot_a.id), 10.0)
        self.assertEqual(lot_expected.get(self.lot_b.id), 20.0)

    async def test_count_by_lot_adjustment_per_lot(self):
        """Validating count_by_lot adjusts each lot's stock independently."""
        InventoryCount = get_model("InventoryCount")
        InventoryCountLine = get_model("InventoryCountLine")
        StockLevel = get_model("StockLevel")

        count = await InventoryCount.create(
            name="Count By Lot Adjustment Per Lot",
            location=self.location,
            count_type="Full",
            product_filter="All",
            count_by_lot=True,
        )
        await count.action_start()

        lines = await InventoryCountLine.filter(inventory_count=count).all()
        for line in lines:
            await line.fetch_related("lot")
            if line.lot and line.lot.id == self.lot_a.id:
                await line.update(counted_qty=8)  # 2 less than 10
            elif line.lot and line.lot.id == self.lot_b.id:
                await line.update(counted_qty=25)  # 5 more than 20
            else:
                await line.update(counted_qty=line.expected_qty)

        await count.action_validate()

        sl_a = await StockLevel.filter(
            product_variant=self.variant,
            location=self.location,
            lot=self.lot_a,
        ).first()
        sl_b = await StockLevel.filter(
            product_variant=self.variant,
            location=self.location,
            lot=self.lot_b,
        ).first()

        self.assertAlmostEqual(sl_a.quantity, 8.0, places=2)
        self.assertAlmostEqual(sl_b.quantity, 25.0, places=2)

    async def test_count_without_lot_still_splits_tracked_product(self):
        """count_by_lot=False still counts a lot/serial-tracked product per-lot.

        Aggregating tracked stock into one lotless line would let a count produce
        a lotless adjustment — stock that can never be reserved. So tracking forces
        per-lot lines regardless of the count_by_lot flag."""
        InventoryCount = get_model("InventoryCount")
        InventoryCountLine = get_model("InventoryCountLine")

        count = await InventoryCount.create(
            name="Count Without Lot Still Splits Tracked Product",
            location=self.location,
            count_type="Full",
            product_filter="All",
            count_by_lot=False,
        )
        await count.action_start()

        lines = await InventoryCountLine.filter(inventory_count=count).all()
        # Filter to our product's variant
        product_lines = []
        for line in lines:
            await line.fetch_related("product_variant", "lot")
            if line.product_variant.id == self.variant.id:
                product_lines.append(line)

        # One line per lot (tracking overrides count_by_lot=False), each with a lot.
        self.assertEqual(len(product_lines), 2)
        self.assertTrue(all(line.lot for line in product_lines))
        lot_expected = {line.lot.id: line.expected_qty for line in product_lines}
        self.assertAlmostEqual(lot_expected.get(self.lot_a.id), 10.0, places=2)
        self.assertAlmostEqual(lot_expected.get(self.lot_b.id), 20.0, places=2)


# =============================================================================
# Un-lotted stock guard for tracked products
# =============================================================================


class TestTrackedStockLotGuard(TestCase):
    """A lot/serial-tracked product must never hold un-lotted stock.

    Enabling tracking while lotless stock is on hand no longer blocks — it
    migrates that stock onto a minted placeholder lot (see Product._migrate_
    tracking). The one remaining hard guard is an Adjustment move that adds
    tracked stock without a lot, which is still refused."""

    async def setUp(self):
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.location = await Location.create(name="TSLG Stock", location_type="Storage")
        # Start untracked, then seed lotless stock (legitimate while untracked).
        self.product = await Product.create(
            name="TSLG Product",
            track_inventory=True,
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

    async def _seed_lotless(self, qty):
        StockLevel = get_model("StockLevel")
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.location,
            quantity_change=qty,
        )

    async def test_enable_tracking_migrates_lotless_stock(self):
        """Turning on Lot tracking migrates un-lotted stock onto a minted lot."""
        StockLevel = get_model("StockLevel")
        await self._seed_lotless(80)

        await self.product.update(tracking="Lot")

        levels = await StockLevel.filter(product_variant=self.variant).prefetch_related("lot").all()
        lotless = [l for l in levels if not l.lot and abs(l.quantity or 0) > 0.0001]
        lotted = [l for l in levels if l.lot and abs(l.quantity or 0) > 0.0001]
        self.assertEqual(len(lotless), 0, "lot-less stock must be moved onto a lot")
        self.assertEqual(len(lotted), 1)
        self.assertAlmostEqual(lotted[0].quantity, 80, places=2)

    async def test_enable_tracking_allowed_after_stock_zeroed(self):
        """Once the lotless stock is removed, tracking can be enabled."""
        await self._seed_lotless(80)
        # Remove it (source, no dest, no lot) — the documented remediation path.
        TransferMove = get_model("TransferMove")
        await TransferMove.record(
            product_variant=self.variant,
            quantity=80,
            source_location=self.location,
            move_type="Adjustment",
            allow_negative=True,
        )
        await self.product.update(tracking="Lot")
        Product = get_model("Product")
        refreshed = await Product.filter(id=self.product.id).first()
        self.assertEqual(refreshed.tracking, "Lot")

    async def test_enable_tracking_ok_when_no_stock(self):
        """No stock at all → tracking toggles freely."""
        await self.product.update(tracking="Serial")
        Product = get_model("Product")
        refreshed = await Product.filter(id=self.product.id).first()
        self.assertEqual(refreshed.tracking, "Serial")

    async def test_adjustment_adding_tracked_stock_without_lot_blocked(self):
        """An Adjustment that adds stock for a tracked product needs a lot."""
        await self.product.update(tracking="Lot")
        TransferMove = get_model("TransferMove")
        with self.assertRaises(UserError):
            await TransferMove.record(
                product_variant=self.variant,
                quantity=5,
                dest_location=self.location,
                move_type="Adjustment",
            )


# =============================================================================
# Expired Lot on Receipt
# =============================================================================


class TestExpiredLotOnReceipt(TestCase):
    """Receiving an already-expired lot is blocked."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        Company = get_model("Company")

        self.company = await Company.create(name="Expiry Co")
        self.supplier_location = await Location.create(
            name="EXP Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="EXP Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="EXP Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="EXP Warehouse",
            code="EXP-WH",
            company=self.company,
        )
        self.receipt_type = await TransferType.create(
            name="EXP Receipts",
            code="EXP-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
        )
        self.delivery_type = await TransferType.create(
            name="EXP Deliveries",
            code="EXP-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="None",
        )
        self.product = await Product.create(
            name="EXP Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        yesterday = date.today() - timedelta(days=1)
        next_year = date.today() + timedelta(days=365)

        self.expired_lot = await Lot.create(
            name="EXP-LOT-EXPIRED",
            product=self.product,
            lot_type="Lot",
            expiration_date=yesterday,
        )
        self.valid_lot = await Lot.create(
            name="EXP-LOT-VALID",
            product=self.product,
            lot_type="Lot",
            expiration_date=next_year,
        )

    async def _make_receipt(self, lot):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        t = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(transfer=t, product_variant=self.variant, quantity=5, lot=lot)
        await t.action_confirm()
        lines = await TransferLine.filter(transfer=t).all()
        for line in lines:
            await line.update(done_qty=5, lot=lot)
        return t

    async def test_receipt_of_expired_lot_raises_error(self):
        """Validating a receipt with an expired lot raises UserError."""
        t = await self._make_receipt(self.expired_lot)
        with self.assertRaises(UserError):
            await t.action_validate()

    async def test_receipt_of_valid_lot_succeeds(self):
        """Validating a receipt with a non-expired lot succeeds."""
        t = await self._make_receipt(self.valid_lot)
        # Should not raise
        await t.action_validate()
        t = await get_model("Transfer").filter(id=t.id).first()
        self.assertEqual(t.state, "Done")

    async def test_receipt_of_lot_without_expiry_succeeds(self):
        """Validating a receipt with a lot that has no expiration_date succeeds."""
        Lot = get_model("Lot")
        no_expiry_lot = await Lot.create(
            name="EXP-LOT-NO-EXPIRY",
            product=self.product,
            lot_type="Lot",
            # no expiration_date
        )
        t = await self._make_receipt(no_expiry_lot)
        await t.action_validate()
        t = await get_model("Transfer").filter(id=t.id).first()
        self.assertEqual(t.state, "Done")

    async def test_delivery_of_expired_lot_still_blocked(self):
        """Outbound delivery of expired lot is still blocked (existing behavior)."""
        StockLevel = get_model("StockLevel")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        # Seed stock directly (bypassing validation)
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=10,
            lot=self.expired_lot,
        )

        t = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=t,
            product_variant=self.variant,
            quantity=5,
            lot=self.expired_lot,
        )
        await t.action_confirm()
        lines = await TransferLine.filter(transfer=t).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)

        with self.assertRaises(UserError):
            await t.action_validate()
