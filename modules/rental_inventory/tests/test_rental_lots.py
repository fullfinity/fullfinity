# SPDX-License-Identifier: Apache-2.0
"""Rented goods tracked by serial or lot number go out and come back as NAMED units.

Before this, a tracked rental product could not be picked up at all while the warehouse
managed rental stock: pickup recorded a move without a lot, and inventory refused it
("requires lot/serial tracking"). Now pickup runs through a stock transfer whose lines
name the units (suggested by reservation, changeable by the operator), the return names
which units came back, and a unit kept by the customer is written off by a scrap order
for its own lot.

Run with:
    ./fullfinity-server -c config.yaml test --module rental_inventory -k rental_lots
"""

from fullfinity.engine.base import get_model, UserError, ValidationError

from fullfinity.modules.rental_inventory.tests.test_rental_inventory import RentalInventoryTestBase


class TrackedRentalBase(RentalInventoryTestBase):
    async def setUp(self):
        await super().setUp()
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        await self._set_toggle(True)
        self.Lot = get_model("Lot")
        self.Transfer = get_model("Transfer")
        self.ScrapOrder = get_model("ScrapOrder")

    async def _tracked(self, name, tracking, lots):
        """A rentable item tracked by ``tracking`` with ``lots`` = {name: qty} on the shelf."""
        variant = await self._rentable(name=name)
        await variant.fetch_related("product")
        await variant.product.update(tracking=tracking)
        made = {}
        for lot_name, qty in lots.items():
            lot = (await self.Lot.create(name=lot_name, product=variant.product.id, lot_type=tracking))[0]
            await self.StockLevel.update_quantity(
                product_variant=variant, location=self.warehouse.location_stock, quantity_change=qty, lot=lot
            )
            made[lot_name] = lot
        return await self.ProductVariant.filter(id=variant.id).first(), made

    async def _start_pickup(self, order):
        await order.action_confirm()
        action = await (await self._reload(order)).action_pickup()
        transfer = await self.Transfer.filter(rental_order=order.id, rental_event="Pickup").order_by("id DESC").first()
        return action, transfer

    async def _validate(self, transfer, lots=None):
        """Mark the pickup done — on exactly the serials ``lots`` when given: a line already
        holding one of them keeps it, the others are switched to the rest (as an operator
        changes a suggested unit on the line)."""
        transfer = await self.Transfer.filter(id=transfer.id).first()
        await transfer.fetch_related("lines")
        wanted = {lot.id: lot for lot in lots or []}
        keep = {line.id for line in transfer.lines if line.lot_id in wanted}
        spare = [lot for lot_id, lot in wanted.items() if lot_id not in {l.lot_id for l in transfer.lines if l.id in keep}]
        for line in transfer.lines:
            if lots and line.id not in keep:
                await line.update(lot=spare.pop(0))
            await line.update(done_qty=1 if lots else line.planned_qty)
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()
        return await self.Transfer.filter(id=transfer.id).first()

    async def _reserve_nothing(self):
        """Internal moves in this warehouse hold no stock — the operator names any unit."""
        transfer_type = await get_model("TransferType").get_internal_transfer_type(warehouse=self.warehouse)
        await transfer_type.update(reservation_policy="None")

    async def _picked_up(self, order, lots=None):
        _action, transfer = await self._start_pickup(order)
        await self._validate(transfer, lots)
        return await self._reload(order)

    async def _units_out(self, order):
        await order.fetch_related("lines")
        out = await self.RentalOrderLine.units_out(line_ids=[l.id for l in order.lines])
        names = {lot.id: lot.name for lot in await self.Lot.filter(id__in=[k[1] for k in out]).all()}
        return {names[lot_id]: qty for (_line, lot_id), qty in out.items()}

    async def _qty_at(self, variant, location, lot):
        levels = await self.StockLevel.filter(
            product_variant=variant.id, location=location.id, lot=lot.id
        ).all()
        return sum(l.quantity for l in levels)

    async def _on_rent(self):
        warehouse = await self.Warehouse.filter(id=self.warehouse.id).first()
        return await warehouse.rental_location()

    async def _wizard(self, order):
        Wizard = get_model("RentalReturnWizard")
        wizard = await Wizard.new({"order": order.id}, ctx={"active_id": order.id})
        defaults = await Wizard._default_get({"active_id": order.id})
        wizard.lines = defaults.get("lines") or []
        return wizard, defaults


class TestSerialRental(TrackedRentalBase):
    async def test_pickup_waits_for_the_warehouse_to_name_the_serials(self):
        variant, lots = await self._tracked("Serial Camera", "Serial", {"CAM-1": 1, "CAM-2": 1, "CAM-3": 1})
        order = await self._order(variant, qty=2.0)

        action, transfer = await self._start_pickup(order)

        self.assertTrue(action, "pickup opens the transfer that names the units")
        self.assertIsNotNone(transfer)
        self.assertEqual((await self._reload(order)).state, "Confirmed", "not out until the units are named")
        await transfer.fetch_related("lines", "lines__lot")
        self.assertEqual(len(transfer.lines), 2, "one line per serial")
        self.assertTrue(all(line.lot for line in transfer.lines), "reservation suggests the serials")

        # The operator swaps one suggested serial for CAM-3.
        await self._validate(transfer, [lots["CAM-1"], lots["CAM-3"]])

        order = await self._reload(order)
        self.assertEqual(order.state, "Picked Up")
        self.assertEqual(await self._units_out(order), {"CAM-1": 1.0, "CAM-3": 1.0})
        on_rent = await self._on_rent()
        self.assertEqual(await self._qty_at(variant, on_rent, lots["CAM-1"]), 1.0)
        self.assertEqual(await self._qty_at(variant, on_rent, lots["CAM-3"]), 1.0)
        self.assertEqual(await self._qty_at(variant, self.warehouse.location_stock, lots["CAM-2"]), 1.0)
        self.assertEqual(order.stock_transfer_count, 1)

    async def test_a_pickup_goes_out_whole(self):
        variant, _lots = await self._tracked("Serial Drone", "Serial", {"DRN-1": 1, "DRN-2": 1})
        order = await self._order(variant, qty=2.0)
        _action, transfer = await self._start_pickup(order)
        transfer = await self.Transfer.filter(id=transfer.id).first()
        await transfer.fetch_related("lines")
        await transfer.lines[0].update(done_qty=1)
        with self.assertRaises(UserError) as caught:
            await transfer.with_ctx(skip_validate_wizard=True).action_validate()
        self.assertIn("1 of 2", str(caught.exception))

    async def test_serial_return_brings_the_same_units_home(self):
        variant, lots = await self._tracked("Serial Projector", "Serial", {"PRJ-1": 1, "PRJ-2": 1})
        order = await self._picked_up(await self._order(variant, qty=2.0))

        wizard, defaults = await self._wizard(order)
        self.assertTrue(defaults["has_lot_rows"])
        self.assertEqual(sorted(row.lot.name for row in wizard.lines), ["PRJ-1", "PRJ-2"], "one row per serial out")
        await wizard.action_confirm_return()

        order = await self._reload(order)
        self.assertEqual(order.state, "Returned")
        self.assertEqual(await self._units_out(order), {})
        for lot in lots.values():
            self.assertEqual(await self._qty_at(variant, self.warehouse.location_stock, lot), 1.0)
            self.assertEqual(await self._qty_at(variant, await self._on_rent(), lot), 0.0)
        returns = await self.Transfer.filter(rental_order=order.id, rental_event="Return", state="Done").all()
        self.assertEqual(len(returns), 1, "the return is a validated transfer naming the units")

    async def test_a_serial_out_on_one_rental_cannot_go_out_on_another(self):
        # Without reservation nothing on the warehouse side stops a unit already out from
        # being named again — the rental's own check has to.
        await self._reserve_nothing()
        variant, lots = await self._tracked("Serial Mixer", "Serial", {"MIX-1": 1, "MIX-2": 1})
        first = await self._picked_up(await self._order(variant, qty=1.0), [lots["MIX-1"]])
        self.assertEqual(await self._units_out(first), {"MIX-1": 1.0})

        second = await self._order(variant, qty=1.0)
        _action, transfer = await self._start_pickup(second)
        with self.assertRaises(UserError) as caught:
            await self._validate(transfer, [lots["MIX-1"]])
        self.assertIn("MIX-1", str(caught.exception))
        self.assertIn(first.name, str(caught.exception), "the message names the rental that has it")

    async def test_units_out_summary_computes_for_a_page_of_lines(self):
        # Lists, the order form and the portal read the summary for many lines at once; the
        # compute runs on that whole set, not one line.
        variant, lots = await self._tracked("Serial Drone", "Serial", {"DRN-1": 1, "DRN-2": 1})
        first = await self._picked_up(await self._order(variant, qty=1.0), [lots["DRN-1"]])
        second = await self._picked_up(await self._order(variant, qty=1.0), [lots["DRN-2"]])
        await first.fetch_related("lines")
        await second.fetch_related("lines")
        ids = [first.lines[0].id, second.lines[0].id]
        page = await self.RentalOrderLine.filter(id__in=ids).order_by("id ASC").all()
        self.assertEqual([line.units_out_summary for line in page], ["DRN-1", "DRN-2"])

    async def test_a_different_serial_returned_is_flagged(self):
        variant, lots = await self._tracked("Serial Light", "Serial", {"LGT-1": 1, "LGT-2": 1})
        first = await self._picked_up(await self._order(variant, qty=1.0), [lots["LGT-1"]])
        second = await self._picked_up(await self._order(variant, qty=1.0), [lots["LGT-2"]])

        wizard, _defaults = await self._wizard(first)
        row = wizard.lines[0]
        row.lot = lots["LGT-2"]
        with self.assertRaises(ValidationError) as caught:
            await row.on_lot_change()
        self.assertIn(second.name, str(caught.exception), "it says where that serial really is")

        # Confirming anyway is refused — nothing moves.
        with self.assertRaises(UserError):
            await wizard.action_confirm_return()
        self.assertEqual(await self._qty_at(variant, await self._on_rent(), lots["LGT-2"]), 1.0)

    async def test_each_unit_keeps_its_condition_and_the_line_reads_the_worst(self):
        variant, lots = await self._tracked("Serial Tripod", "Serial", {"TRP-1": 1, "TRP-2": 1})
        order = await self._picked_up(await self._order(variant, qty=2.0), [lots["TRP-1"], lots["TRP-2"]])

        wizard, _defaults = await self._wizard(order)
        # Damaged first, Good last: the last row must not decide the line.
        rows = sorted(wizard.lines, key=lambda row: row.lot.name, reverse=True)
        wizard.lines = rows
        for row in rows:
            row.return_condition = "Damaged" if row.lot.name == "TRP-2" else "Good"
        await wizard.action_confirm_return()

        line = await self.RentalOrderLine.filter(order=order.id, display_type="Product").first()
        self.assertEqual(line.return_condition, "Damaged", "the worst condition among the units")
        units = {lot.name: (qty, condition) for lot, qty, condition in await line.returned_unit_conditions()}
        self.assertEqual(units, {"TRP-1": (1.0, "Good"), "TRP-2": (1.0, "Damaged")})

    async def test_a_serial_not_returned_is_written_off_as_lost(self):
        variant, lots = await self._tracked("Serial Radio", "Serial", {"RAD-1": 1, "RAD-2": 1})
        order = await self._picked_up(await self._order(variant, qty=2.0), [lots["RAD-1"], lots["RAD-2"]])

        wizard, _defaults = await self._wizard(order)
        for row in wizard.lines:
            if row.lot.name == "RAD-2":
                row.return_condition = "Lost"
        await wizard.action_confirm_return()

        order = await self._reload(order)
        self.assertEqual(order.state, "Returned")
        self.assertEqual(await self._units_out(order), {})
        self.assertEqual(await self._qty_at(variant, self.warehouse.location_stock, lots["RAD-1"]), 1.0)
        self.assertEqual(await self._qty_at(variant, await self._on_rent(), lots["RAD-2"]), 0.0)
        scraps = await self.ScrapOrder.filter(lot=lots["RAD-2"].id, state="Done").all()
        self.assertEqual(len(scraps), 1, "the lost serial is written off by its own scrap order")
        self.assertEqual(scraps[0].reason, "Lost")


class TestLotRental(TrackedRentalBase):
    async def test_lot_tracked_partial_return(self):
        variant, lots = await self._tracked("Lot Barrier", "Lot", {"BAR-A": 5, "BAR-B": 5})
        order = await self._picked_up(await self._order(variant, qty=6.0))
        out = await self._units_out(order)
        self.assertEqual(sum(out.values()), 6.0, "six units out, across the lots reserved")

        wizard, _defaults = await self._wizard(order)
        self.assertEqual(sum(row.quantity_out for row in wizard.lines), 6.0)
        # Three come back from the first lot row, nothing from the rest.
        first = wizard.lines[0]
        first_lot = first.lot.name
        for row in wizard.lines:
            row.qty_returned = 3.0 if row is first else 0.0
        await wizard.action_confirm_return()

        order = await self._reload(order)
        self.assertEqual(order.state, "Picked Up", "a partial return leaves the rental out")
        after = await self._units_out(order)
        expected = dict(out)
        expected[first_lot] -= 3.0
        self.assertEqual(after, {k: v for k, v in expected.items() if v > 0})
        self.assertEqual(
            await self._qty_at(variant, await self._on_rent(), lots[first_lot]), expected[first_lot]
        )

        # The rest comes back without naming anything: everything out is the only answer.
        await order._complete_return(None)
        self.assertEqual(await self._units_out(await self._reload(order)), {})


class TestUntrackedUnchanged(TrackedRentalBase):
    async def test_an_untracked_item_still_moves_in_one_step(self):
        variant = await self._rentable(name="Plain Ladder")
        await self._stock(variant, 4)
        order = await self._order(variant, qty=2.0)
        await order.action_confirm()
        result = await (await self._reload(order)).action_pickup()

        order = await self._reload(order)
        self.assertIsNone(result, "no transfer to visit")
        self.assertEqual(order.state, "Picked Up")
        self.assertEqual(order.stock_transfer_count, 0)
        self.assertEqual(await self._on_hand(variant), 2.0)
        await self._return(order)
        self.assertEqual(await self._on_hand(variant), 4.0)
