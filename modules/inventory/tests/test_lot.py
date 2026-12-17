# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, AccessError
from datetime import date, timedelta


class TestLot(TestCase):
    """Test Lot model."""

    async def setUp(self):
        """Set up test fixtures."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.product = await Product.create(
            name="Tracked Product",
            track_inventory=True,
            tracking="Lot",
        )

        self.serial_product = await Product.create(
            name="Serial Product",
            track_inventory=True,
            tracking="Serial",
        )

    async def test_create_lot(self):
        """Test creating a lot."""
        Lot = get_model("Lot")

        lot = await Lot.create(
            name="LOT-001",
            product=self.product,
            lot_type="Lot",
        )

        self.assertIsNotNone(lot.id)
        self.assertEqual(lot.name, "LOT-001")
        self.assertEqual(lot.lot_type, "Lot")

    async def test_create_serial(self):
        """Test creating a serial number."""
        Lot = get_model("Lot")

        serial = await Lot.create(
            name="SN-001",
            product=self.serial_product,
            lot_type="Serial",
        )

        self.assertIsNotNone(serial.id)
        self.assertEqual(serial.lot_type, "Serial")

    async def test_lot_expiration_date(self):
        """Test lot with expiration date."""
        Lot = get_model("Lot")

        expiry = date.today() + timedelta(days=30)
        alert = date.today() + timedelta(days=25)

        lot = await Lot.create(
            name="LOT-EXP",
            product=self.product,
            lot_type="Lot",
            expiration_date=expiry,
            alert_date=alert,
        )

        self.assertEqual(lot.expiration_date, expiry)
        self.assertEqual(lot.alert_date, alert)


class TestLotTracking(TestCase):
    """Test lot tracking in transfers."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")

        self.company = await Company.create(name="Test Company Lot")
        self.warehouse = await Warehouse.create(
            name="Test Warehouse Lot",
            code="TWL",
            company=self.company,
        )

        self.src_location = await Location.create(
            name="Supplier",
            location_type="Supplier",
        )

        self.dest_location = await Location.create(
            name="Stock",
            location_type="Storage",
        )

        self.transfer_type = await TransferType.create(
            name="Receipts",
            code="IN-LOT",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.src_location,
            default_dest_location=self.dest_location,
        )

        self.product = await Product.create(
            name="Lot Tracked Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.product_variant = await ProductVariant.filter(product=self.product).first()

        self.lot = await Lot.create(
            name="LOT-TEST-001",
            product=self.product,
            lot_type="Lot",
        )

    async def test_transfer_with_lot(self):
        """Test transfer with lot tracking."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")
        LotTraceability = get_model("LotTraceability")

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
            lot=self.lot,
        )

        await transfer.action_confirm()

        # Set done_qty on the created line
        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(done_qty=10)

        await transfer.action_validate()

        # Check stock level was created with lot
        stock_level = await StockLevel.filter(
            product_variant=self.product_variant,
            location=self.dest_location,
            lot=self.lot,
        ).first()

        self.assertIsNotNone(stock_level)
        self.assertEqual(stock_level.quantity, 10)

        await LotTraceability.rebuild_for_lot(self.lot)
        entries = await LotTraceability.filter(lot=self.lot).all()
        self.assertNotEmpty(entries)

    async def test_lot_required_validation(self):
        """Test that lot is required for tracked products."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )

        # Create plan without lot for tracked product
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=10,
            # No lot specified
        )

        await transfer.action_confirm()

        # Setting done_qty without a lot on a tracked product is now rejected at
        # the update() itself — the lot-tracking constraint runs on every write
        # path, not only at action_validate().
        line = await TransferLine.filter(transfer=transfer).first()
        with self.assertRaises(Exception):
            await line.update(done_qty=10)


class TestSerialTracking(TestCase):
    """Test serial number tracking."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")

        self.company = await Company.create(name="Test Company SN")
        self.warehouse = await Warehouse.create(
            name="Test Warehouse SN",
            code="TWSN",
            company=self.company,
        )

        self.src_location = await Location.create(
            name="Supplier",
            location_type="Supplier",
        )

        self.dest_location = await Location.create(
            name="Stock",
            location_type="Storage",
        )

        self.transfer_type = await TransferType.create(
            name="Receipts",
            code="IN-SN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.src_location,
            default_dest_location=self.dest_location,
        )

        self.product = await Product.create(
            name="Serial Product",
            track_inventory=True,
            tracking="Serial",
        )
        self.product_variant = await ProductVariant.filter(product=self.product).first()

        self.serial = await Lot.create(
            name="SN-TEST-001",
            product=self.product,
            lot_type="Serial",
        )

    async def test_serial_quantity_must_be_one(self):
        """Test that serial tracked products must have quantity 1."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )

        # Create plan with quantity > 1 for serial product
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=5,
            lot=self.serial,
        )

        await transfer.action_confirm()

        # Serial-tracked lines must have qty 1 — setting done_qty=5 is now
        # rejected at the update() itself (the constraint runs on every write
        # path), not deferred to action_validate().
        line = await TransferLine.filter(transfer=transfer).first()
        with self.assertRaises(Exception):
            await line.update(done_qty=5)

    async def test_serial_quantity_one_succeeds(self):
        """Test that serial with quantity 1 succeeds."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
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
            quantity=1,
        )

        await transfer.action_confirm()

        # Set done_qty and lot on the created line (serial lot set on line, not plan)
        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(done_qty=1, lot=self.serial)

        await transfer.action_validate()

        stock_level = await StockLevel.filter(
            product_variant=self.product_variant,
            location=self.dest_location,
            lot=self.serial,
        ).first()

        self.assertIsNotNone(stock_level)
        self.assertEqual(stock_level.quantity, 1)


class LotQuarantineTestBase(TestCase):
    """Shared fixture: a lot-tracked product with 20 on hand and a strict delivery type."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="Quarantine Co")
        self.stock_loc = await Location.create(name="QUA Stock", location_type="Storage")
        self.customer_loc = await Location.create(name="QUA Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="QUA WH", code="QUA-WH", company=self.company)
        self.delivery_type = await TransferType.create(
            name="QUA Deliveries",
            code="QUA-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_loc,
            default_dest_location=self.customer_loc,
            reservation_policy="Strict",
        )

        self.product = await Product.create(
            name="QUA Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.lot = await Lot.create(name="QUA-LOT-001", product=self.product, lot_type="Lot")

        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_loc,
            quantity_change=20,
            lot=self.lot,
        )


class TestLotQuarantine(LotQuarantineTestBase):
    """Lot hold/release/recall state transitions and reservation blocking."""

    async def test_new_lot_is_active(self):
        """Lots are Active by default."""
        Lot = get_model("Lot")
        lot = await Lot.create(name="QUA-LOT-NEW", product=self.product, lot_type="Lot")
        self.assertEqual(lot.lot_state, "Active")

    async def test_action_hold_sets_on_hold(self):
        """action_hold transitions Active → On Hold."""
        Lot = get_model("Lot")
        await self.lot.action_hold()
        lot = await Lot.filter(id=self.lot.id).first()
        self.assertEqual(lot.lot_state, "On Hold")

    async def test_action_release_sets_active(self):
        """action_release transitions On Hold → Active."""
        Lot = get_model("Lot")
        await self.lot.action_hold()
        await self.lot.action_release()
        lot = await Lot.filter(id=self.lot.id).first()
        self.assertEqual(lot.lot_state, "Active")

    async def test_action_recall_sets_recalled(self):
        """action_recall transitions any state → Recalled."""
        Lot = get_model("Lot")
        await self.lot.action_recall()
        lot = await Lot.filter(id=self.lot.id).first()
        self.assertEqual(lot.lot_state, "Recalled")

    async def test_recall_button_asks_first(self):
        """Recall blocks the lot immediately and only a manager can lift it, so the button
        carries a confirmation prompt (a misclick guard — the method still guards itself)."""
        view = await get_model("UiView").filter(identifier="lot_form_view").first()
        buttons = [
            node
            for node in view.arch
            if node.get("type") == "actionButton" and node.get("anchor") == "action_recall"
        ]
        self.assertEqual(len(buttons), 1, "lot form should declare exactly one Recall button")
        confirm = buttons[0]["properties"].get("confirm")
        # Stored in the canonical shape, whatever the author wrote.
        self.assertIsInstance(confirm, dict)
        self.assertTrue(confirm.get("message"))
        self.assertEqual(confirm.get("variant"), "danger")

    async def test_cannot_hold_already_held_lot(self):
        """action_hold on an On Hold lot raises UserError."""
        await self.lot.action_hold()
        with self.assertRaises(UserError):
            await self.lot.action_hold()

    async def test_cannot_release_active_lot(self):
        """action_release on an Active lot raises UserError."""
        with self.assertRaises(UserError):
            await self.lot.action_release()

    # --- Reservation blocking tests ---

    async def test_held_lot_cannot_be_reserved(self):
        """Delivery for an On Hold lot confirms to Waiting state — stock not reservable."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        await self.lot.action_hold()

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_loc,
            dest_location=self.customer_loc,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=10,
            lot=self.lot,
        )
        # Confirm succeeds but transfer goes to Waiting (held lot stock is excluded)
        await transfer.action_confirm()
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Waiting")

        # Reserving reports a no-op rather than raising: held lot stock stays
        # unreservable, and the button says so instead of failing the click.
        result = await transfer.action_reserve_stock()
        self.assertEqual(result["color"], "orange")
        self.assertIn("awaiting stock", result["message"])
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Waiting")

    async def test_recalled_lot_cannot_be_reserved(self):
        """Delivery for a Recalled lot confirms to Waiting state — stock not reservable."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        await self.lot.action_recall()

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_loc,
            dest_location=self.customer_loc,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=10,
            lot=self.lot,
        )
        await transfer.action_confirm()
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Waiting")

        # A recalled lot stays unreservable — reported, not raised.
        result = await transfer.action_reserve_stock()
        self.assertEqual(result["color"], "orange")
        self.assertIn("awaiting stock", result["message"])
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Waiting")

    async def test_released_lot_can_be_reserved(self):
        """After releasing a held lot, it can be reserved again."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        await self.lot.action_hold()
        await self.lot.action_release()

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_loc,
            dest_location=self.customer_loc,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=10,
            lot=self.lot,
        )
        await transfer.action_confirm()  # Should not raise

        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Ready")
        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertGreater(len(lines), 0)


class TestLotRecallReinstatement(LotQuarantineTestBase):
    """A recall is lift-able, but only deliberately.

    Recalled is not a dead end — batches do get investigated and cleared — but the way
    back is a manager-only action that lands on On Hold, and `lot_state` is frozen on a
    recalled lot so no ordinary write can reinstate it behind that action's back.
    """

    async def test_reinstate_returns_recalled_lot_to_on_hold(self):
        """A manager lifting a recall lands the lot on On Hold, not straight to Active."""
        Lot = get_model("Lot")
        await self.lot.action_recall()

        async with self.act_as_role("inventory_manager_group"):
            await self.lot.action_reinstate()

        lot = await Lot.filter(id=self.lot.id).first()
        self.assertEqual(lot.lot_state, "On Hold")

    async def test_reinstated_lot_still_unpickable_until_released(self):
        """Lifting a recall alone never makes the stock reservable again."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        await self.lot.action_recall()
        async with self.act_as_role("inventory_manager_group"):
            await self.lot.action_reinstate()

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_loc,
            dest_location=self.customer_loc,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=10,
            lot=self.lot,
        )
        await transfer.action_confirm()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Waiting")

        # ...and a second, separate decision (Release) is what makes it pickable.
        await self.lot.action_release()
        lot = await get_model("Lot").filter(id=self.lot.id).first()
        self.assertEqual(lot.lot_state, "Active")

    async def test_reinstate_requires_inventory_manager(self):
        """A warehouse user cannot lift a recall, even calling the method directly."""
        Lot = get_model("Lot")
        await self.lot.action_recall()

        async with self.act_as_role("inventory_user_group"):
            with self.assertRaises(AccessError):
                await self.lot.action_reinstate()

        lot = await Lot.filter(id=self.lot.id).first()
        self.assertEqual(lot.lot_state, "Recalled")

    async def test_cannot_reinstate_a_lot_that_is_not_recalled(self):
        """Reinstate is only a transition out of Recalled."""
        async with self.act_as_role("inventory_manager_group"):
            with self.assertRaises(UserError):
                await self.lot.action_reinstate()

    async def test_bare_write_cannot_lift_a_recall(self):
        """A plain lot_state write on a recalled lot is refused by the freeze.

        This is the hole the action exists to close: without it, an import or an
        /api/execute call could silently return recalled goods to Active.
        """
        Lot = get_model("Lot")
        await self.lot.action_recall()
        # Load the lot the way a request does — the freeze condition is judged against the
        # record's persisted state as loaded.
        fresh = await Lot.filter(id=self.lot.id).first()

        async with self.act_as_role("inventory_manager_group"):
            with self.assertRaises(UserError):
                await fresh.update(lot_state="Active")

        lot = await Lot.filter(id=self.lot.id).first()
        self.assertEqual(lot.lot_state, "Recalled")

    async def test_bare_state_write_still_allowed_when_not_recalled(self):
        """The freeze is scoped to Recalled — ordinary transitions are untouched.

        Guards the two-rule split: a field stays writable if ANY matching rule exempts
        it, so collapsing these into one rule would silently unfreeze the recall.
        """
        Lot = get_model("Lot")
        fresh = await Lot.filter(id=self.lot.id).first()
        async with self.act_as_role("inventory_manager_group"):
            await fresh.update(lot_state="On Hold")

        lot = await Lot.filter(id=self.lot.id).first()
        self.assertEqual(lot.lot_state, "On Hold")

    async def test_recall_and_its_lifting_are_tracked(self):
        """Both transitions land on the lot's messages as the audit trail."""
        Message = get_model("Message")
        await self.lot.action_recall()
        async with self.act_as_role("inventory_manager_group"):
            await self.lot.action_reinstate()

        tracked = await Message.filter(
            model="Lot", document=self.lot.id, message_type="Tracking"
        ).count()
        self.assertGreaterEqual(tracked, 2)
