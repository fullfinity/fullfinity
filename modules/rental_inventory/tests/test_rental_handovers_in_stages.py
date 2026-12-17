# SPDX-License-Identifier: Apache-2.0
"""Rented stock goes out in stages and units are swapped by name.

A pickup in stages must move exactly what each stage handed over — never the whole line —
and a swap of a unit with a serial number must bring that serial home and send the named
replacement out, so the serial history shows both and units-out is still right.

Run with:
    ./fullfinity-server -c config.yaml test --module rental_inventory -k handovers_in_stages
"""

from fullfinity.engine.base import get_model, UserError

from fullfinity.modules.rental_inventory.tests.test_rental_lots import TrackedRentalBase


class TestStagedPickup(TrackedRentalBase):
    async def test_untracked_goods_move_only_what_each_pickup_handed_over(self):
        variant = await self._rentable(name="Staged Barrier")
        await self._stock(variant, 10)
        order = await self._order(variant, qty=6.0)
        await order.action_confirm()
        order = await self._reload(order)
        line = await self.RentalOrderLine.filter(order=order.id).first()

        await order._pick_up({line.id: 2.0})
        on_rent = await self._on_rent()
        self.assertEqual(await self._on_hand(variant), 8.0)
        await (await self._reload(order)).action_pickup()
        self.assertEqual(await self._on_hand(variant), 4.0)
        levels = await self.StockLevel.filter(product_variant=variant.id, location=on_rent.id).all()
        self.assertEqual(sum(l.quantity for l in levels), 6.0)

    async def test_a_serial_pickup_can_carry_part_of_a_line(self):
        variant, lots = await self._tracked("Staged Laser", "Serial", {"LZ-1": 1, "LZ-2": 1, "LZ-3": 1})
        order = await self._order(variant, qty=3.0)
        await order.action_confirm()
        order = await self._reload(order)
        line = await self.RentalOrderLine.filter(order=order.id).first()

        await order._pick_up({line.id: 1.0})
        transfer = await self.Transfer.filter(rental_order=order.id, rental_event="Pickup").first()
        await self._validate(transfer, [lots["LZ-1"]])
        order = await self._reload(order)
        line = await self.RentalOrderLine.filter(id=line.id).first()
        self.assertEqual(order.state, "Picked Up")
        self.assertEqual((line.qty_picked_up, line.qty_out), (1.0, 1.0))
        self.assertEqual(await self._units_out(order), {"LZ-1": 1.0})
        self.assertTrue(order.pickup_pending)


class TestSwapByName(TrackedRentalBase):
    async def _swap(self, line, returned, replacement, quantity=1.0):
        Wizard = get_model("RentalSwapWizard")
        defaults = await Wizard._default_get({"active_id": line.id})
        wizard = await Wizard.new({
            "rental_line": line.id, "quantity_out": defaults["quantity_out"], "quantity": quantity,
            "return_condition": "Damaged", "is_tracked": defaults["is_tracked"],
            "lot_returned": returned.id if returned else None,
            "lot_replacement": replacement.id if replacement else None,
        }, ctx={"active_id": line.id})
        return await wizard.action_confirm_swap()

    async def test_the_serial_that_came_back_is_home_and_its_replacement_is_out(self):
        variant, lots = await self._tracked("Swap Generator", "Serial", {"GEN-1": 1, "GEN-2": 1})
        order = await self._picked_up(await self._order(variant, qty=1.0), [lots["GEN-1"]])
        line = await self.RentalOrderLine.filter(order=order.id).first()

        await self._swap(line, lots["GEN-1"], lots["GEN-2"])

        self.assertEqual(await self._units_out(order), {"GEN-2": 1.0})
        on_rent = await self._on_rent()
        self.assertEqual(await self._qty_at(variant, self.warehouse.location_stock, lots["GEN-1"]), 1.0)
        self.assertEqual(await self._qty_at(variant, on_rent, lots["GEN-2"]), 1.0)
        line = await self.RentalOrderLine.filter(id=line.id).first()
        self.assertEqual(line.qty_out, 1.0)
        self.assertEqual((await self._reload(order)).state, "Picked Up")

        # The replacement comes back like any unit out.
        wizard, _defaults = await self._wizard(await self._reload(order))
        self.assertEqual([row.lot.name for row in wizard.lines], ["GEN-2"])
        await wizard.action_confirm_return()
        self.assertEqual((await self._reload(order)).state, "Returned")

    async def test_a_swap_must_name_both_units(self):
        variant, lots = await self._tracked("Swap Saw", "Serial", {"SAW-1": 1, "SAW-2": 1})
        order = await self._picked_up(await self._order(variant, qty=1.0), [lots["SAW-1"]])
        line = await self.RentalOrderLine.filter(order=order.id).first()
        with self.assertRaises(UserError):
            await self._swap(line, lots["SAW-1"], None)

    async def test_a_replacement_already_out_is_refused(self):
        await self._reserve_nothing()
        variant, lots = await self._tracked("Swap Pump", "Serial", {"PMP-1": 1, "PMP-2": 1})
        first = await self._picked_up(await self._order(variant, qty=1.0), [lots["PMP-1"]])
        second = await self._picked_up(await self._order(variant, qty=1.0), [lots["PMP-2"]])
        line = await self.RentalOrderLine.filter(order=first.id).first()
        with self.assertRaises(UserError):
            await self._swap(line, lots["PMP-1"], lots["PMP-2"])
        self.assertEqual(await self._units_out(second), {"PMP-2": 1.0})

    async def test_a_replacement_held_for_another_pickup_is_refused(self):
        """The replacement is on the shelf but promised to another rental's pickup. The
        swap's transfer can hold none of it, so it is refused by name — not recorded whole
        while the unit stays behind."""
        variant, lots = await self._tracked("Swap Drill", "Serial", {"DRL-1": 1, "DRL-2": 1})
        first = await self._picked_up(await self._order(variant, qty=1.0), [lots["DRL-1"]])
        second = await self._order(variant, qty=1.0)
        await second.action_confirm()
        second = await self._reload(second)
        second_line = await self.RentalOrderLine.filter(order=second.id).first()
        await second._pick_up({second_line.id: 1.0})

        line = await self.RentalOrderLine.filter(order=first.id).first()
        # Refused by name. (The request's transaction undoes the half already written —
        # bringing DRL-1 home — which a test, sharing one transaction, cannot show.)
        with self.assertRaises(UserError) as refused:
            await self._swap(line, lots["DRL-1"], lots["DRL-2"])
        self.assertIn("DRL-2", str(refused.exception))
        self.assertEqual(await self._units_out(await self._reload(second)), {})

    async def test_untracked_units_swap_without_moving_stock(self):
        variant = await self._rentable(name="Swap Cone")
        await self._stock(variant, 5)
        order = await self._order(variant, qty=2.0)
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        line = await self.RentalOrderLine.filter(order=order.id).first()
        await self._swap(line, None, None)
        self.assertEqual(await self._on_hand(variant), 3.0)
        self.assertEqual((await self.RentalOrderLine.filter(id=line.id).first()).qty_out, 2.0)
