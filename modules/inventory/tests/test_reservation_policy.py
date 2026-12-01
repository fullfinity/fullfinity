# SPDX-License-Identifier: Apache-2.0
"""
Tests for the transfer type's reservation policy (Strict / Partial / None).

The policy is the ONLY control over how much stock must be held before a transfer can
be completed — there is no second global setting. Strict has to survive the fact that
recording a pick moves a Waiting transfer to In Progress, which is a validatable state.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k "reservation_policy"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestReservationPolicy(TestCase):
    """Strict/Partial/None decide the Ready threshold AND whether validation is allowed."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="Reservation Policy Co")
        self.stock_location = await Location.create(name="RP Stock", location_type="Storage")
        self.customer_location = await Location.create(name="RP Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="RP Warehouse", code="RP-WH", company=self.company)

        common = {
            "direction": "Outbound",
            "move_type": "Delivery",
            "warehouse": self.warehouse,
            "default_source_location": self.stock_location,
            "default_dest_location": self.customer_location,
            "backorder_policy": "Never",
        }
        self.strict_type = await TransferType.create(
            name="RP Strict", code="RP-STRICT", reservation_policy="Strict", **common
        )
        self.partial_type = await TransferType.create(
            name="RP Partial", code="RP-PARTIAL", reservation_policy="Partial", **common
        )
        self.none_type = await TransferType.create(
            name="RP None", code="RP-NONE", reservation_policy="None", **common
        )

        self.product = await Product.create(name="RP Product", track_inventory=True, tracking="None")
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Only 5 on hand — every "short" case below demands 10.
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=5,
        )

    async def _confirmed_delivery(self, transfer_type, qty):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=transfer_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=qty)
        await transfer.action_confirm()
        return await Transfer.filter(id=transfer.id).first()

    async def _set_done_on_lines(self, transfer):
        """Record a pick for every RESERVED line — what flips Waiting → In Progress.

        Mirrors what "Mark all done" does: a line with no reservation is demand still
        waiting for stock, and filling it in would tell the warehouse to hand over goods it
        does not have. Every unit now carries a line whether or not stock is behind it, so
        this has to distinguish the two; before, an unreserved unit simply had no row.
        """
        TransferLine = get_model("TransferLine")
        await transfer.fetch_related("transfer_type")
        # A transfer that never reserves has no claims to read — every line on it is the
        # pick list (a receipt, a return, a "None" policy), and always was.
        reserves = (
            (transfer.transfer_type.reservation_policy or "Strict") != "None"
            and transfer.transfer_type.move_type != "Receipt"
            and not transfer.is_return
        )
        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            if reserves and not line.reservation_id:
                continue
            await line.update(done_qty=line.planned_qty)
        return lines

    async def test_the_reserved_reading_carries_its_own_colour(self):
        """Red nothing, orange part, green all — so the grid can be scanned rather than read.

        Blank on a receipt, where nothing is ever held and a colour would invent a problem.
        """
        TransferLine = get_model("TransferLine")

        # Fully held.
        transfer = await self._confirmed_delivery(self.partial_type, 5)
        line = (await TransferLine.filter(transfer=transfer).all())[0]
        await line.compute_reserved_qty()
        self.assertEqual(line.reserved_color, "green")
        self.assertEqual(line.reserved_summary.split()[0], "5/5")

        # Nothing held. Note a LINE is never orange: it is split per reservation, so it
        # either holds its whole quantity or none of it. Partial coverage of a DEMAND shows
        # as two rows — one green, one red — which is why the colour lives on the line and
        # the "partly reserved" reading lives on the transfer's own banner.
        await get_model("StockReservation").release_for_document("Transfer", transfer.id)
        line = await TransferLine.filter(id=line.id).first()
        await line.compute_reserved_qty()
        self.assertEqual(line.reserved_color, "red")
        self.assertEqual(line.reserved_summary.split()[0], "0/5")

    async def test_mark_all_done_fills_a_receipt(self):
        """A receipt never reserves, so "every line the warehouse can hand over" is all of
        them. Restating that predicate as "policy is not None and not a return" left receipts
        out — they carry a policy like any other type and hold nothing against it — so Mark
        All Done filled no line and offered a backorder for goods already in the building.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferType = get_model("TransferType")
        Location = get_model("Location")
        Wizard = get_model("TransferValidateWizard")

        supplier_location = await Location.create(
            name="RP Supplier MAD", location_type="Supplier"
        )
        # A real reservation policy, as every receipt type carries — that is exactly what
        # the old predicate keyed on.
        receipt_type = await TransferType.create(
            name="RP Receipts MAD",
            code="RP-IN-MAD",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=supplier_location,
            default_dest_location=self.stock_location,
            reservation_policy="Strict",
        )
        transfer = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=self.warehouse,
            source_location=supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer, product_variant=self.variant, quantity=7
        )
        await transfer.action_confirm()
        line = (await TransferLine.filter(transfer=transfer).all())[0]
        self.assertIsNone(line.reservation_id, "a receipt holds nothing")

        wizard = await Wizard.new({"transfer": transfer.id}, init_mode=False)
        await wizard.action_mark_all_done()

        line = await TransferLine.filter(id=line.id).first()
        self.assertAlmostEqual(
            line.done_qty, 7, places=2, msg="the goods are in the building; record them"
        )
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

    async def test_backorder_toggle_hidden_on_a_fully_lined_receipt(self):
        """The Mark-Transfer-Done wizard offers a backorder only for what it will NOT fill.

        `is_partial` drives that toggle, and it asked what is HELD — but a receipt holds
        nothing, ever, so a receipt that is about to be recorded in full read as partial and
        offered a backorder for goods already in the building. What Mark All Done leaves
        behind is demand with no LINE on a transfer that reserves nothing, and unreserved
        demand only where the transfer reserves.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferType = get_model("TransferType")
        Location = get_model("Location")
        Wizard = get_model("TransferValidateWizard")

        supplier_location = await Location.create(
            name="RP Supplier BOT", location_type="Supplier"
        )
        receipt_type = await TransferType.create(
            name="RP Receipts BOT",
            code="RP-IN-BOT",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=supplier_location,
            default_dest_location=self.stock_location,
            reservation_policy="Strict",
            backorder_policy="Ask",
        )
        transfer = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=self.warehouse,
            source_location=supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer, product_variant=self.variant, quantity=7
        )
        await transfer.action_confirm()
        transfer = await Transfer.filter(id=transfer.id).first()
        line = (await TransferLine.filter(transfer=transfer).all())[0]
        self.assertIsNone(line.reservation_id, "a receipt holds nothing")
        self.assertAlmostEqual(line.planned_qty, 7, places=2, msg="every unit has a row")

        wizard = await Wizard.new({"transfer": transfer.id}, ctx={"active_id": transfer.id})
        self.assertFalse(
            wizard.is_partial,
            "every unit is lined and Mark All Done fills them — nothing to back-order",
        )

        # And the toggle told the truth: recording it leaves no backorder behind.
        await wizard.action_mark_all_done()
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")
        self.assertIsNone(await Transfer.filter(backorder_of=transfer.id).first())

    async def test_backorder_toggle_shown_when_stock_is_short(self):
        """The reserving branch still answers yes — 5 on hand against 10 demanded."""
        Transfer = get_model("Transfer")
        TransferType = get_model("TransferType")
        Wizard = get_model("TransferValidateWizard")

        ask_type = await TransferType.create(
            name="RP Ask",
            code="RP-ASK",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="Partial",
            backorder_policy="Ask",
        )
        transfer = await self._confirmed_delivery(ask_type, 10)

        wizard = await Wizard.new({"transfer": transfer.id}, ctx={"active_id": transfer.id})
        self.assertTrue(
            wizard.is_partial,
            "Mark All Done ships the 5 held and leaves 5 waiting on stock",
        )

    async def test_unreserve_leaves_the_same_screen_as_a_confirm_with_no_stock(self):
        """Two routes to "nothing is held" must not show two different screens.

        Confirming with no stock left a row reading 0/N; Unreserve DELETED every row. Same
        state, one grid with work on it and one blank. Unreserve used to be how "nothing is
        reserved" got said — back when a line only existed for stock already secured — and
        that stopped being true once every unit got a row.
        """
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        transfer = await self._confirmed_delivery(self.partial_type, 5)
        before = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(before), 1)
        self.assertIsNotNone(before[0].reservation_id)

        await transfer.action_unreserve_stock()

        after = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(after), 1, "the work stays; only the claim on stock goes")
        self.assertEqual(after[0].id, before[0].id, "and it is the same row")
        self.assertIsNone(after[0].reservation_id)
        self.assertIsNone(after[0].lot_id, "the lot named stock this transfer no longer holds")
        self.assertAlmostEqual(after[0].planned_qty, 5, places=2, msg="still 5 units to move")

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Waiting")

        # And it goes back, into the same row rather than beside it.
        await transfer.reserve_available_stock()
        again = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(again), 1, "reserving fills the waiting row, it does not add one")
        self.assertEqual(again[0].id, before[0].id)
        self.assertIsNotNone(again[0].reservation_id)

    async def test_the_banner_says_nothing_when_nothing_is_held(self):
        """The banner and the Reserve button must not contradict each other.

        It branched on "are there any lines?", which meant "was anything reserved?" only
        while lines existed solely for reserved stock. Every unit carries a line now, so it
        announced "only part of the demand could be reserved" over a transfer holding
        nothing — while Reserve Stock's own toast correctly said "Nothing reserved".
        """
        transfer = await self._confirmed_delivery(self.partial_type, 10)
        await get_model("StockReservation").release_for_document("Transfer", transfer.id)
        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        await transfer.compute_reservation_notice()

        self.assertIn("No stock is available", transfer.reservation_notice)
        self.assertNotIn("Only part", transfer.reservation_notice)

    async def test_the_banner_says_partly_when_some_is_held(self):
        transfer = await self._confirmed_delivery(self.partial_type, 10)
        await transfer.compute_reservation_notice()

        self.assertIn("Only part", transfer.reservation_notice)

    async def test_the_banner_names_what_is_still_awaited(self):
        """"The outstanding quantity" is not something a reader can act on when a picking
        has three lines and one of them is short. The banner names it (capped, so its
        length does not grow with the picking)."""
        transfer = await self._confirmed_delivery(self.partial_type, 10)
        await transfer.compute_reservation_notice()

        await transfer.fetch_related("plans")
        variant = transfer.plans[0].product_variant
        await variant.get_display_name()
        self.assertIn(variant.display_name, transfer.reservation_notice)

    async def test_strict_stays_waiting_when_short(self):
        """Strict + partial availability → the available stock is still held, but not Ready."""
        transfer = await self._confirmed_delivery(self.strict_type, 10)

        self.assertEqual(transfer.state, "Waiting")
        self.assertFalse(transfer.is_fully_reserved)

        # The 5 that were available are reserved regardless — confirmation never fails.
        # The other 5 get a line too: every unit that has to move is on the grid, and the
        # line reports whether stock is behind it. Coverage is read from the reservations,
        # not from the row count.
        lines = await get_model("TransferLine").filter(transfer=transfer).all()
        self.assertAlmostEqual(sum(line.planned_qty for line in lines), 10.0, places=2)
        self.assertAlmostEqual(
            sum(line.planned_qty for line in lines if line.reservation_id), 5.0, places=2,
            msg="only the available 5 are actually held",
        )

    async def test_strict_refuses_validation_while_short(self):
        """The bug this guards: picking the reserved part moved the transfer to In Progress,
        and validation then went through with half the demand unreserved."""
        Transfer = get_model("Transfer")

        transfer = await self._confirmed_delivery(self.strict_type, 10)
        await self._set_done_on_lines(transfer)

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "In Progress")

        with self.assertRaises(UserError):
            await transfer.with_ctx(skip_validate_wizard=True).action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertNotEqual(transfer.state, "Done")

    async def test_strict_validates_once_fully_reserved(self):
        """Strict is a threshold, not a block: demand within stock completes normally."""
        Transfer = get_model("Transfer")

        transfer = await self._confirmed_delivery(self.strict_type, 5)
        self.assertEqual(transfer.state, "Ready")
        self.assertTrue(transfer.is_fully_reserved)

        await self._set_done_on_lines(transfer)
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

    async def test_partial_is_ready_and_completes_what_was_picked(self):
        """Partial → Ready on any reservation, and validation ships the picked quantity."""
        Transfer = get_model("Transfer")

        transfer = await self._confirmed_delivery(self.partial_type, 10)
        self.assertEqual(transfer.state, "Ready")
        self.assertFalse(transfer.is_fully_reserved)

        await self._set_done_on_lines(transfer)
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

    async def test_none_policy_is_ready_without_reservations(self):
        """None skips reservation entirely — Ready immediately, no StockReservation rows."""
        StockReservation = get_model("StockReservation")

        transfer = await self._confirmed_delivery(self.none_type, 10)

        self.assertEqual(transfer.state, "Ready")
        reservations = await StockReservation.filter(origin_model="Transfer", origin_id=transfer.id).all()
        self.assertEqual(len(reservations), 0)

    async def test_receipts_ignore_strict_policy(self):
        """A receipt takes nothing from stock, so Strict must not gate it."""
        Transfer = get_model("Transfer")
        TransferType = get_model("TransferType")
        Location = get_model("Location")

        supplier_location = await Location.create(name="RP Supplier", location_type="Supplier")
        receipt_type = await TransferType.create(
            name="RP Receipts",
            code="RP-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=supplier_location,
            default_dest_location=self.stock_location,
            backorder_policy="Never",
            reservation_policy="Strict",
        )

        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        transfer = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=self.warehouse,
            source_location=supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=10)
        await transfer.action_confirm()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Ready")

        await self._set_done_on_lines(transfer)
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")
