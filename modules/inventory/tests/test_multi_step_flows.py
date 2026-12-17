# SPDX-License-Identifier: Apache-2.0
"""End-to-end walks of the multi-step warehouse presets.

Every test here follows the STOCK, hop by hop, from one end of a flow to the other —
not just that the transfers were created. That distinction matters: a delivery chain
built in the wrong order (the shipment first, taking stock straight to the customer,
with the picks trailing behind) passed every shape-level test in the suite while
letting a user ship an order before anything was picked.

Presets are changed on an EXISTING warehouse and re-read past the identity map, which
is the state a record is in when the form posts an update — and the only way the
reconfiguration path gets exercised at all.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k multi_step
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class MultiStepFlowBase(TestCase):
    """Warehouse + product fixture and the hop-by-hop helpers."""

    async def setUp(self):
        Company = get_model("Company")
        Product = get_model("Product")

        self.company = await Company.create(name="MS Flow Co")
        self.product = await Product.create(name="MS Product", track_inventory=True)
        self.variant = await get_model("ProductVariant").filter(product=self.product.id).first()

    async def _warehouse(self, code, reception_steps=None, delivery_steps=None):
        """A warehouse whose presets were changed AFTER it existed, like a real one."""
        Warehouse = get_model("Warehouse")

        warehouse = await Warehouse.create(name=f"MS {code}", code=code, company=self.company)
        vals = {}
        if reception_steps:
            vals["reception_steps"] = reception_steps
        if delivery_steps:
            vals["delivery_steps"] = delivery_steps
        if vals:
            # Past the identity map: a plain re-read hands back the cached instance with
            # its location relations still resolved, and never exercises the update path.
            warehouse = await Warehouse.filter(id=warehouse.id).bypass_cache().first()
            await warehouse.update(**vals)

        warehouse = await Warehouse.filter(id=warehouse.id).bypass_cache().first()
        await warehouse.fetch_related(
            "location_stock", "location_input", "location_quality",
            "location_output", "location_packing",
        )
        return warehouse

    async def _stock(self, location, quantity):
        StockLevel = get_model("StockLevel")
        await StockLevel.update_quantity(
            product_variant=self.variant, location=location, quantity_change=quantity
        )

    async def _on_hand(self, location_id):
        StockLevel = get_model("StockLevel")
        return await StockLevel.filter(
            product_variant=self.variant.id, location=location_id
        ).sum("quantity") or 0.0

    async def _transfer(self, warehouse, type_code, quantity, **overrides):
        """A confirmed transfer of `type_code`, taking its locations from the type."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        transfer_type = await TransferType.filter(code=type_code, warehouse=warehouse.id).first()
        self.assertIsNotNone(transfer_type, f"warehouse {warehouse.code} has no {type_code} type")

        transfer = await Transfer.create(
            transfer_type=transfer_type, warehouse=warehouse, **overrides
        )
        await TransferPlan.create(
            transfer=transfer, product_variant=self.variant, quantity=quantity
        )
        await transfer.action_confirm()
        return await Transfer.filter(id=transfer.id).first()

    async def _mark_done(self, transfer, quantity=None):
        """Complete `transfer`, moving `quantity` (default: everything it holds)."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.filter(id=transfer.id).first()
        remaining = quantity
        for line in await TransferLine.filter(transfer=transfer.id).order_by("id ASC").all():
            if remaining is None:
                await line.update(done_qty=line.planned_qty)
                continue
            take = min(remaining, line.planned_qty or 0)
            await line.update(done_qty=take)
            remaining -= take

        transfer = await Transfer.filter(id=transfer.id).first()
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()
        return await Transfer.filter(id=transfer.id).first()

    async def _next_leg(self, transfer):
        """The leg released by completing `transfer`."""
        Transfer = get_model("Transfer")
        leg = await Transfer.filter(origin_transfer=transfer.id).first()
        self.assertIsNotNone(leg, f"completing {transfer.name} should release the next leg")
        return leg

    def _assert_on_hand(self, actual, expected, location_name):
        self.assertAlmostEqual(actual, expected, places=2, msg=f"on hand at {location_name}")


class TestMultiStepReception(MultiStepFlowBase):
    """Goods arrive at the dock and work their way in."""

    async def test_multi_step_two_step_reception_walks_stock_to_its_shelf(self):
        warehouse = await self._warehouse("MS2IN", reception_steps="Two-Step")
        input_id = warehouse.location_input_id
        stock_id = warehouse.location_stock_id

        receipt = await self._transfer(warehouse, "MS2IN-IN", 6)

        # 1. Receive: supplier -> input.
        receipt = await self._mark_done(receipt)
        self.assertEqual(receipt.state, "Done")
        self._assert_on_hand(await self._on_hand(input_id), 6.0, "Input")
        self._assert_on_hand(await self._on_hand(stock_id), 0.0, "Stock")

        # 2. Store: input -> stock.
        store = await self._next_leg(receipt)
        self.assertEqual(store.chain_state, "Ready")
        await self._mark_done(store)
        self._assert_on_hand(await self._on_hand(input_id), 0.0, "Input")
        self._assert_on_hand(await self._on_hand(stock_id), 6.0, "Stock")

    async def test_multi_step_three_step_reception_walks_stock_through_qc(self):
        warehouse = await self._warehouse("MS3IN", reception_steps="Three-Step")
        input_id = warehouse.location_input_id
        quality_id = warehouse.location_quality_id
        stock_id = warehouse.location_stock_id

        receipt = await self._transfer(warehouse, "MS3IN-IN", 6)

        # The inward legs are confirmed and queued, not Draft — same rule as the
        # delivery chain: a leg created by confirmation is never left unconfirmed.
        inward = await self._next_leg(receipt)
        self.assertEqual(inward.state, "Waiting")
        self.assertEqual(inward.chain_state, "Pending")

        # 1. Receive: supplier -> input.
        receipt = await self._mark_done(receipt)
        self._assert_on_hand(await self._on_hand(input_id), 6.0, "Input")

        # 2. Inspect: input -> quality control.
        inspect = await self._next_leg(receipt)
        await self._mark_done(inspect)
        self._assert_on_hand(await self._on_hand(input_id), 0.0, "Input")
        self._assert_on_hand(await self._on_hand(quality_id), 6.0, "Quality Control")

        # 3. Store: quality control -> stock.
        store = await self._next_leg(inspect)
        await self._mark_done(store)
        self._assert_on_hand(await self._on_hand(quality_id), 0.0, "Quality Control")
        self._assert_on_hand(await self._on_hand(stock_id), 6.0, "Stock")

    async def test_multi_step_reception_carries_only_what_actually_arrived(self):
        """A short receipt must not tell the rest of the chain to move what never came."""
        warehouse = await self._warehouse("MSPIN", reception_steps="Two-Step")
        input_id = warehouse.location_input_id
        stock_id = warehouse.location_stock_id

        receipt = await self._transfer(warehouse, "MSPIN-IN", 10)
        receipt = await self._mark_done(receipt, quantity=4)
        self._assert_on_hand(await self._on_hand(input_id), 4.0, "Input")

        store = await self._next_leg(receipt)
        TransferPlan = get_model("TransferPlan")
        demand = sum(
            plan.quantity or 0 for plan in await TransferPlan.filter(transfer=store.id).all()
        )
        self.assertAlmostEqual(demand, 4.0, places=2, msg="the next leg should demand what arrived")

        await self._mark_done(store)
        self._assert_on_hand(await self._on_hand(input_id), 0.0, "Input")
        self._assert_on_hand(await self._on_hand(stock_id), 4.0, "Stock")


class TestMultiStepDelivery(MultiStepFlowBase):
    """Goods are picked out of stock and work their way to the customer."""

    async def _customer_location(self):
        return await get_model("Location").filter(location_type="Customer").first()

    async def test_multi_step_two_step_delivery_walks_stock_to_the_customer(self):
        warehouse = await self._warehouse("MS2OUT", delivery_steps="Two-Step")
        stock_id = warehouse.location_stock_id
        output_id = warehouse.location_output_id
        await self._stock(warehouse.location_stock, 10)

        shipment = await self._transfer(
            warehouse, "MS2OUT-OUT", 4, dest_location=await self._customer_location()
        )

        # The shipment is the LAST leg: it leaves from output and waits for the pick.
        self.assertEqual(shipment.chain_state, "Pending")
        self.assertEqual(shipment.source_location_id, output_id)

        # 1. Pick: stock -> output.
        Transfer = get_model("Transfer")
        pick = await Transfer.filter(
            warehouse=warehouse.id, source_location=stock_id, id__neq=shipment.id
        ).first()
        self.assertIsNotNone(pick, "a two-step delivery must raise a pick out of stock")
        await self._mark_done(pick)
        self._assert_on_hand(await self._on_hand(stock_id), 6.0, "Stock")
        self._assert_on_hand(await self._on_hand(output_id), 4.0, "Output")

        # 2. Ship: output -> customer.
        shipment = await Transfer.filter(id=shipment.id).first()
        self.assertEqual(shipment.chain_state, "Ready")
        shipment = await self._mark_done(shipment)
        self.assertEqual(shipment.state, "Done")
        self._assert_on_hand(await self._on_hand(output_id), 0.0, "Output")
        self._assert_on_hand(await self._on_hand(stock_id), 6.0, "Stock")

    async def test_multi_step_returning_each_leg_walks_the_goods_back_to_stock(self):
        """Ship, return the shipment, then press Create Return on the pick (issue #1).

        The pick's button answered the browser with the new Transfer RECORD, which the
        response encoder could not serialise — the button failed on every leg the sales
        and purchase doors do not take over (an Internal pick always). It opens the
        return instead, and each leg's return moves the goods one hop back.
        """
        import json

        Transfer = get_model("Transfer")
        warehouse = await self._warehouse("MSRET", delivery_steps="Two-Step")
        stock_id = warehouse.location_stock_id
        output_id = warehouse.location_output_id
        await self._stock(warehouse.location_stock, 10)

        shipment = await self._transfer(
            warehouse, "MSRET-OUT", 4, dest_location=await self._customer_location()
        )
        pick = await Transfer.filter(
            warehouse=warehouse.id, source_location=stock_id, id__neq=shipment.id
        ).first()
        pick = await self._mark_done(pick)
        await self._mark_done(shipment)

        # Back from the customer to output.
        shipment = await Transfer.filter(id=shipment.id).first()
        shipment_return = await shipment.create_return_transfer()
        legs_before = await Transfer.filter(warehouse=warehouse.id).count()
        await shipment_return.action_confirm()
        # Retracing one done leg is not new demand: no pick is raised around the return.
        self.assertEqual(await Transfer.filter(warehouse=warehouse.id).count(), legs_before)
        await self._mark_done(shipment_return)
        self._assert_on_hand(await self._on_hand(output_id), 4.0, "Output")

        # The pick's button: an action the browser can take, opening the new return.
        action = await pick.action_create_return()
        json.dumps(action)  # what the endpoint sends must encode
        self.assertEqual(action.get("model"), "Transfer")
        pick_return = await Transfer.filter(return_transfer=pick.id).first()
        self.assertIsNotNone(pick_return)
        self.assertEqual(action["record_id"], pick_return.id)
        self.assertEqual(pick_return.source_location_id, output_id)
        self.assertEqual(pick_return.dest_location_id, stock_id)

        await pick_return.action_confirm()
        await self._mark_done(pick_return)
        self._assert_on_hand(await self._on_hand(output_id), 0.0, "Output")
        self._assert_on_hand(await self._on_hand(stock_id), 10.0, "Stock")

    async def test_pending_chain_leg_says_why_it_is_waiting(self):
        """A leg queued behind its pick must explain itself on the Reservations tab.

        It has nothing to reserve until the pick drops the goods at its source, and both
        `_reservation_status` and `_check_availability` short-circuit on that — which used
        to leave a Waiting shipment with a completely blank tab: no lines, no alert, no
        Reserve button, no reason. It must say what it is waiting for, and it must NOT cry
        "insufficient stock" over stock that is already on its way.
        """
        warehouse = await self._warehouse("MSWHY", delivery_steps="Two-Step")
        await self._stock(warehouse.location_stock, 10)

        Transfer = get_model("Transfer")
        shipment = await self._transfer(
            warehouse, "MSWHY-OUT", 4, dest_location=await self._customer_location()
        )
        self.assertEqual(shipment.chain_state, "Pending")
        self.assertEqual(shipment.state, "Waiting")

        pick = await Transfer.filter(
            warehouse=warehouse.id,
            source_location=warehouse.location_stock_id,
            id__neq=shipment.id,
        ).first()

        # Informational, names the leg it waits on, and no shortfall warning beside it.
        self.assertEqual(shipment.reservation_notice or "", "")
        self.assertIn(pick.name, shipment.incoming_stock_notice or "")

        # Once the pick lands the goods are here and reserved — both banners fall silent.
        await self._mark_done(pick)
        shipment = await Transfer.filter(id=shipment.id).first()
        self.assertEqual(shipment.state, "Ready")
        self.assertEqual(shipment.incoming_stock_notice or "", "")
        self.assertEqual(shipment.reservation_notice or "", "")

    async def test_multi_step_three_step_delivery_walks_stock_through_packing(self):
        warehouse = await self._warehouse("MS3OUT", delivery_steps="Three-Step")
        stock_id = warehouse.location_stock_id
        packing_id = warehouse.location_packing_id
        output_id = warehouse.location_output_id
        await self._stock(warehouse.location_stock, 10)

        shipment = await self._transfer(
            warehouse, "MS3OUT-OUT", 4, dest_location=await self._customer_location()
        )
        self.assertEqual(shipment.chain_state, "Pending")
        self.assertEqual(shipment.source_location_id, output_id)

        Transfer = get_model("Transfer")
        pick = await Transfer.filter(
            warehouse=warehouse.id, source_location=stock_id, id__neq=shipment.id
        ).first()

        # Confirmation states the WHOLE chain: the pick is workable now, and every leg
        # queued behind it is Waiting. A follower left at the field default showed up as
        # "Draft" beside a Waiting shipment, offering to confirm already-confirmed work.
        self.assertEqual(pick.state, "Ready")
        pack_leg = await self._next_leg(pick)
        self.assertEqual(pack_leg.source_location_id, packing_id)
        self.assertEqual(pack_leg.state, "Waiting")
        self.assertEqual(pack_leg.chain_state, "Pending")
        self.assertEqual(shipment.state, "Waiting")

        # 1. Pick: stock -> packing.
        await self._mark_done(pick)
        self._assert_on_hand(await self._on_hand(stock_id), 6.0, "Stock")
        self._assert_on_hand(await self._on_hand(packing_id), 4.0, "Packing")

        # 2. Pack: packing -> output.
        pack = await self._next_leg(pick)
        await self._mark_done(pack)
        self._assert_on_hand(await self._on_hand(packing_id), 0.0, "Packing")
        self._assert_on_hand(await self._on_hand(output_id), 4.0, "Output")

        # 3. Ship: output -> customer.
        shipment = await Transfer.filter(id=shipment.id).first()
        self.assertEqual(shipment.chain_state, "Ready")
        shipment = await self._mark_done(shipment)
        self.assertEqual(shipment.state, "Done")
        self._assert_on_hand(await self._on_hand(output_id), 0.0, "Output")

    async def test_multi_step_delivery_carries_only_what_was_actually_picked(self):
        """A short pick must not hand the rest of the chain stock it never moved."""
        warehouse = await self._warehouse("MSPOUT", delivery_steps="Two-Step")
        stock_id = warehouse.location_stock_id
        output_id = warehouse.location_output_id
        await self._stock(warehouse.location_stock, 10)

        shipment = await self._transfer(
            warehouse, "MSPOUT-OUT", 8, dest_location=await self._customer_location()
        )

        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        pick = await Transfer.filter(
            warehouse=warehouse.id, source_location=stock_id, id__neq=shipment.id
        ).first()
        await self._mark_done(pick, quantity=5)

        self._assert_on_hand(await self._on_hand(stock_id), 5.0, "Stock")
        self._assert_on_hand(await self._on_hand(output_id), 5.0, "Output")

        shipment = await Transfer.filter(id=shipment.id).first()
        demand = sum(
            plan.quantity or 0 for plan in await TransferPlan.filter(transfer=shipment.id).all()
        )
        self.assertAlmostEqual(
            demand, 5.0, places=2, msg="the shipment should ship what was picked, not what was ordered"
        )

        shipment = await self._mark_done(shipment)
        self.assertEqual(shipment.state, "Done")
        self._assert_on_hand(await self._on_hand(output_id), 0.0, "Output")


class TestMultiStepBackorders(MultiStepFlowBase):
    """A leg validated short leaves a backorder — and that backorder is still in the flow.

    The balance of a hop is the same demand crossing the same two locations, so it must
    reach the customer by the same road. Detached from the chain it went as far as the
    next staging location and stopped: nothing pointed at it, so completing it promoted
    nothing and the goods sat in the packing zone while the order read short-delivered.
    """

    async def _customer_location(self):
        return await get_model("Location").filter(location_type="Customer").first()

    async def _demand(self, transfer):
        TransferPlan = get_model("TransferPlan")
        return sum(
            plan.quantity or 0 for plan in await TransferPlan.filter(transfer=transfer.id).all()
        )

    async def _three_step_delivery(self, code, quantity, stocked):
        """A confirmed three-step delivery, returned as (warehouse, pick, pack, shipment)."""
        Transfer = get_model("Transfer")
        warehouse = await self._warehouse(code, delivery_steps="Three-Step")
        await self._stock(warehouse.location_stock, stocked)

        shipment = await self._transfer(
            warehouse, f"{code}-OUT", quantity, dest_location=await self._customer_location()
        )
        pick = await Transfer.filter(
            warehouse=warehouse.id,
            source_location=warehouse.location_stock_id,
            id__neq=shipment.id,
        ).first()
        return warehouse, pick, await self._next_leg(pick), shipment

    async def test_pick_backorder_tops_up_the_leg_still_waiting_on_it(self):
        """The second half of a short pick must reach the pack leg holding the first."""
        Transfer = get_model("Transfer")
        warehouse, pick, pack, shipment = await self._three_step_delivery("BOA", 10, 100)
        packing_id = warehouse.location_packing_id
        output_id = warehouse.location_output_id

        # Pick 4 of 10; the balance becomes a backorder.
        await self._mark_done(pick, quantity=4)
        backorder = await Transfer.filter(backorder_of=pick.id).first()
        self.assertIsNotNone(backorder, "a short pick should leave the balance in a backorder")
        self.assertAlmostEqual(await self._demand(backorder), 6.0, places=2)

        # The backorder is part of the flow, not a loose transfer beside it.
        self.assertEqual(backorder.origin_transfer_id, pick.origin_transfer_id)
        self.assertAlmostEqual(await self._demand(await Transfer.filter(id=pack.id).first()), 4.0)

        # Picking the balance tops the pack leg back up to the full order.
        await self._mark_done(backorder)
        pack = await Transfer.filter(id=pack.id).first()
        self.assertAlmostEqual(
            await self._demand(pack), 10.0, places=2,
            msg="the pack leg should now expect everything both picks delivered",
        )
        self._assert_on_hand(await self._on_hand(packing_id), 10.0, "Packing")

        # And the whole order walks out.
        await self._mark_done(pack)
        await self._mark_done(await Transfer.filter(id=shipment.id).first())
        self._assert_on_hand(await self._on_hand(packing_id), 0.0, "Packing")
        self._assert_on_hand(await self._on_hand(output_id), 0.0, "Output")

    async def test_pick_backorder_raises_a_second_pass_when_the_rest_already_shipped(self):
        """The balance arriving after the flow finished gets its own way out, not a corner."""
        Transfer = get_model("Transfer")
        warehouse, pick, pack, shipment = await self._three_step_delivery("BOB", 10, 100)
        packing_id = warehouse.location_packing_id
        output_id = warehouse.location_output_id

        # Ship the 4 that were picked, all the way to the customer.
        await self._mark_done(pick, quantity=4)
        await self._mark_done(await Transfer.filter(id=pack.id).first())
        await self._mark_done(await Transfer.filter(id=shipment.id).first())

        # Now the missing 6 are picked — every leg ahead of them is already Done.
        backorder = await Transfer.filter(backorder_of=pick.id).first()
        await self._mark_done(backorder)

        pack_again = await Transfer.filter(backorder_of=pack.id).first()
        self.assertIsNotNone(
            pack_again, "goods delivered after the pack leg closed need a second pass at it"
        )
        self.assertAlmostEqual(await self._demand(pack_again), 6.0, places=2)
        self.assertEqual(pack_again.state, "Ready")

        await self._mark_done(pack_again)
        ship_again = await Transfer.filter(backorder_of=shipment.id).first()
        self.assertIsNotNone(ship_again, "and a second shipment to take them to the customer")
        self.assertAlmostEqual(await self._demand(ship_again), 6.0, places=2)

        await self._mark_done(ship_again)
        self._assert_on_hand(await self._on_hand(packing_id), 0.0, "Packing")
        self._assert_on_hand(await self._on_hand(output_id), 0.0, "Output")

    async def test_shipment_backorder_ships_what_is_staged_instead_of_picking_again(self):
        """A short shipment must not send the warehouse back to the shelf.

        The balance is already standing in output. Rebuilding the chain for it raised a
        fresh pick AND pack for the same units, so the warehouse fetched them twice and
        the second batch was left in output with nothing to carry it out.
        """
        Transfer = get_model("Transfer")
        warehouse, pick, pack, shipment = await self._three_step_delivery("BOC", 10, 100)
        stock_id = warehouse.location_stock_id
        output_id = warehouse.location_output_id

        await self._mark_done(pick)
        await self._mark_done(await Transfer.filter(id=pack.id).first())
        await self._mark_done(await Transfer.filter(id=shipment.id).first(), quantity=4)

        backorder = await Transfer.filter(backorder_of=shipment.id).first()
        self.assertIsNotNone(backorder)
        self.assertEqual(backorder.source_location_id, output_id)
        self.assertAlmostEqual(await self._demand(backorder), 6.0, places=2)

        # Nothing new was raised against stock: the goods are already staged.
        self.assertEqual(
            await Transfer.filter(warehouse=warehouse.id, source_location=stock_id).count(),
            1,
            "the balance is in output — a shipment backorder must not pick it again",
        )
        self._assert_on_hand(await self._on_hand(stock_id), 90.0, "Stock")
        self._assert_on_hand(await self._on_hand(output_id), 6.0, "Output")

        backorder = await self._mark_done(backorder)
        self.assertEqual(backorder.state, "Done")
        self._assert_on_hand(await self._on_hand(stock_id), 90.0, "Stock")
        self._assert_on_hand(await self._on_hand(output_id), 0.0, "Output")

    async def test_receipt_backorder_walks_the_rest_of_the_delivery_inward(self):
        """A supplier's second drop must work its way in like the first."""
        Transfer = get_model("Transfer")
        warehouse = await self._warehouse("BOD", reception_steps="Three-Step")
        input_id = warehouse.location_input_id
        stock_id = warehouse.location_stock_id

        receipt = await self._transfer(warehouse, "BOD-IN", 10)
        inspect = await self._next_leg(receipt)

        # Only 6 of the 10 turn up.
        await self._mark_done(receipt, quantity=6)
        self._assert_on_hand(await self._on_hand(input_id), 6.0, "Input")
        self.assertAlmostEqual(
            await self._demand(await Transfer.filter(id=inspect.id).first()), 6.0, places=2
        )

        # The rest arrives later and joins the same inward walk.
        backorder = await Transfer.filter(backorder_of=receipt.id).first()
        self.assertIsNotNone(backorder)
        await self._mark_done(backorder)

        inspect = await Transfer.filter(id=inspect.id).first()
        self.assertAlmostEqual(
            await self._demand(inspect), 10.0, places=2,
            msg="the inspection leg should cover both deliveries",
        )
        self._assert_on_hand(await self._on_hand(input_id), 10.0, "Input")

        await self._mark_done(inspect)
        await self._mark_done(await self._next_leg(inspect))
        self._assert_on_hand(await self._on_hand(input_id), 0.0, "Input")
        self._assert_on_hand(await self._on_hand(stock_id), 10.0, "Stock")

    async def test_a_leg_not_yet_run_keeps_its_demand(self):
        """Promotion moves ONE hop: it must not reach past the leg it releases.

        Walking the whole chain overwrote the shipment's demand with the pack leg's done
        quantity — zero, because the packing had not happened — so a three-step delivery
        read "0 to ship", flagged Ready, while its goods were still in the packing zone.
        """
        Transfer = get_model("Transfer")
        _, pick, pack, shipment = await self._three_step_delivery("BOE", 10, 100)

        await self._mark_done(pick)

        shipment = await Transfer.filter(id=shipment.id).first()
        self.assertAlmostEqual(await self._demand(shipment), 10.0, places=2)
        self.assertEqual(
            shipment.chain_state, "Pending",
            "nothing has reached output yet — the shipment is still queued",
        )

        # It is released only when the leg actually feeding it is done.
        await self._mark_done(await Transfer.filter(id=pack.id).first())
        shipment = await Transfer.filter(id=shipment.id).first()
        self.assertEqual(shipment.chain_state, "Ready")
        self.assertAlmostEqual(await self._demand(shipment), 10.0, places=2)


class TestMultiStepCancellation(MultiStepFlowBase):
    """Cancelling one leg has to account for the whole flow around it.

    Cancelling only ever propagated forwards, so calling off a shipment left its pick
    and pack running: the warehouse carried on staging goods for a delivery that no
    longer existed. And cancelling is PAPERWORK — it cannot un-carry a pallet — so any
    goods a completed leg had already staged were simply abandoned in the packing zone,
    silently, in a location no ordinary pick draws from.
    """

    async def _customer_location(self):
        return await get_model("Location").filter(location_type="Customer").first()

    async def _three_step_delivery(self, code, quantity=10, stocked=100):
        Transfer = get_model("Transfer")
        warehouse = await self._warehouse(code, delivery_steps="Three-Step")
        await self._stock(warehouse.location_stock, stocked)
        shipment = await self._transfer(
            warehouse, f"{code}-OUT", quantity, dest_location=await self._customer_location()
        )
        pick = await Transfer.filter(
            warehouse=warehouse.id,
            source_location=warehouse.location_stock_id,
            id__neq=shipment.id,
        ).first()
        return warehouse, pick, await self._next_leg(pick), shipment

    async def test_cancelling_a_leg_calls_off_the_work_that_fed_it(self):
        """Nothing has moved yet, so the whole flow stands down and stock is untouched."""
        Transfer = get_model("Transfer")
        warehouse, pick, pack, shipment = await self._three_step_delivery("CNA")

        await (await Transfer.filter(id=shipment.id).first()).action_cancel()

        for leg in (pick, pack, shipment):
            fresh = await Transfer.filter(id=leg.id).first()
            self.assertEqual(
                fresh.state, "Cancelled",
                f"{fresh.name} exists only to serve the cancelled shipment",
            )
        self._assert_on_hand(await self._on_hand(warehouse.location_stock_id), 100.0, "Stock")

    async def test_cancelling_a_leg_sends_staged_goods_home(self):
        """Goods already picked to the packing zone get a real movement back to stock."""
        Transfer = get_model("Transfer")
        warehouse, pick, pack, shipment = await self._three_step_delivery("CNB")
        stock_id = warehouse.location_stock_id
        packing_id = warehouse.location_packing_id

        await self._mark_done(await Transfer.filter(id=pick.id).first())
        self._assert_on_hand(await self._on_hand(packing_id), 10.0, "Packing")

        await (await Transfer.filter(id=pack.id).first()).action_cancel()

        # Cancelling moved nothing by itself — the pallet is still in the packing zone.
        self._assert_on_hand(await self._on_hand(packing_id), 10.0, "Packing")

        returns = await Transfer.filter(
            warehouse=warehouse.id,
            id__nin=[pick.id, pack.id, shipment.id],
        ).all()
        self.assertEqual(len(returns), 1, "exactly one return movement, not one per cancelled leg")
        home = returns[0]
        self.assertEqual(home.source_location_id, packing_id)
        self.assertEqual(home.dest_location_id, stock_id)
        self.assertEqual(home.state, "Ready")

        # It is an ordinary transfer: someone carries the goods back and validates it.
        await self._mark_done(home)
        self._assert_on_hand(await self._on_hand(packing_id), 0.0, "Packing")
        self._assert_on_hand(await self._on_hand(stock_id), 100.0, "Stock")

    async def test_a_feeder_serving_other_work_is_left_alone(self):
        """A pick merged across orders is still owed to the other one."""
        Transfer = get_model("Transfer")
        TransferType = get_model("TransferType")
        warehouse, pick, pack, shipment = await self._three_step_delivery("CNC")

        # A second leg drawing on the same pick — what a merged/grouped pick looks like.
        internal_tt = await TransferType.get_internal_transfer_type(warehouse=warehouse)
        await Transfer.create(
            transfer_type=internal_tt,
            warehouse=warehouse,
            source_location=warehouse.location_packing,
            dest_location=warehouse.location_output,
            origin_transfer=pick,
            chain_state="Pending",
        )

        await (await Transfer.filter(id=shipment.id).first()).action_cancel()

        self.assertEqual((await Transfer.filter(id=pack.id).first()).state, "Cancelled")
        self.assertNotEqual(
            (await Transfer.filter(id=pick.id).first()).state, "Cancelled",
            "the pick still feeds live work and must not be called off with this order",
        )

    async def test_cancelling_a_put_away_leaves_the_goods_at_the_dock(self):
        """Received goods belong at the dock, not sent 'home' to a shelf they never left.

        The return exists to undo what THIS flow moved. A reception took the goods from
        a supplier, so there is nowhere inside the warehouse to put them back: sending
        them to stock would perform the very put-away that was just cancelled.
        """
        Transfer = get_model("Transfer")
        warehouse = await self._warehouse("CND", reception_steps="Three-Step")
        input_id = warehouse.location_input_id

        receipt = await self._transfer(warehouse, "CND-IN", 10)
        inspect = await self._next_leg(receipt)
        await self._mark_done(receipt)
        self._assert_on_hand(await self._on_hand(input_id), 10.0, "Input")

        await (await Transfer.filter(id=inspect.id).first()).action_cancel()

        self.assertEqual(
            await Transfer.filter(warehouse=warehouse.id).count(), 3,
            "no return movement should be invented for goods that came from a supplier",
        )
        self._assert_on_hand(await self._on_hand(input_id), 10.0, "Input")
        self._assert_on_hand(await self._on_hand(warehouse.location_stock_id), 0.0, "Stock")


class TestMultiStepCarriesPackaging(MultiStepFlowBase):
    """The pack an order was written in survives every leg of the chain.

    A three-step delivery is pick → pack → ship. The shipment holds the demand; the
    upstream legs are built at confirmation by copying it. Copying without the packaging
    left the pick and pack legs working in loose units while the order said cases.
    """

    async def test_three_step_delivery_carries_the_pack_to_every_leg(self):
        ProductPackaging = get_model("ProductPackaging")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        packaging = await ProductPackaging.create(
            name="Case of 12", product=self.product.id, qty=12.0
        )
        warehouse = await self._warehouse("MSPACK", delivery_steps="Three-Step")
        await self._stock(warehouse.location_stock, 24)

        transfer_type = await TransferType.filter(code="MSPACK-OUT", warehouse=warehouse.id).first()
        self.assertIsNotNone(transfer_type)
        shipment = await Transfer.create(
            transfer_type=transfer_type,
            warehouse=warehouse,
            dest_location=await get_model("Location").filter(location_type="Customer").first(),
        )
        # The demand is written in cases, the way an order in cases writes it — before
        # confirmation, which is when the upstream legs are built from it.
        await TransferPlan.create(
            transfer=shipment,
            product_variant=self.variant,
            quantity=24,
            packaging=packaging.id,
            packaging_qty=2.0,
        )
        shipment = await Transfer.filter(id=shipment.id).first()
        await shipment.action_confirm()

        legs = await Transfer.filter(warehouse=warehouse.id).all()
        self.assertEqual(len(legs), 3, "a three-step delivery has pick, pack and ship legs")

        for leg in legs:
            plans = await TransferPlan.filter(transfer=leg.id).all()
            self.assertTrue(plans, f"{leg.name} should carry demand")
            for plan in plans:
                self.assertEqual(plan.packaging_id, packaging.id, f"{leg.name} lost the packaging")
                self.assertAlmostEqual(plan.packaging_qty, 2.0, places=3)

        # And the operator's grid on the workable leg shows it too.
        pick = await Transfer.filter(
            warehouse=warehouse.id, source_location=warehouse.location_stock_id
        ).first()
        lines = await TransferLine.filter(transfer=pick.id).all()
        self.assertTrue(lines, "the pick leg should have exploded into lines")
        for line in lines:
            self.assertEqual(line.packaging_id, packaging.id)


class TestMultiStepKeepsTheUnit(MultiStepFlowBase):
    """A demand written in Dozens stays in Dozens on every leg and every line it splits into."""

    async def _dozen_delivery(self, code, stocked, second_bin=0):
        """``second_bin`` puts that many units in a bin inside stock, so the demand is held
        as two rows — one per bin — the way a pick spread across shelves is."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        self.dozen = await get_model("UoM").filter(identifier="uom_dozen").first()
        warehouse = await self._warehouse(code, delivery_steps="Three-Step")
        if stocked:
            await self._stock(warehouse.location_stock, stocked)
        if second_bin:
            bin_ = (await get_model("Location").create(
                name=f"{code} Bin", location_type="Storage",
                parent=warehouse.location_stock_id, warehouse=warehouse.id))[0]
            await self._stock(bin_, second_bin)
        transfer_type = await TransferType.filter(code=f"{code}-OUT", warehouse=warehouse.id).first()
        shipment = await Transfer.create(
            transfer_type=transfer_type, warehouse=warehouse,
            dest_location=await get_model("Location").filter(location_type="Customer").first(),
        )
        await TransferPlan.create(transfer=shipment, product_variant=self.variant, quantity=1, uom=self.dozen.id)
        shipment = await Transfer.filter(id=shipment.id).first()
        await shipment.action_confirm()
        pick = await Transfer.filter(
            warehouse=warehouse.id, source_location=warehouse.location_stock_id).first()
        return warehouse, pick

    async def _units(self, transfer):
        TransferLine = get_model("TransferLine")
        return [(l.id, l.uom_id, round(l.planned_qty, 4))
                for l in await TransferLine.filter(transfer=transfer.id).order_by("id").all()]

    async def _assert_dozens(self, transfer, when):
        for line_id, uom_id, qty in await self._units(transfer):
            self.assertEqual(uom_id, self.dozen.id, f"{when}: line {line_id} ({qty}) lost its Dozen")

    async def test_a_short_pick_in_dozens_moves_what_was_picked(self):
        Transfer = get_model("Transfer")
        warehouse, pick = await self._dozen_delivery("DZA", 5)
        await self._assert_dozens(pick, "confirmed")
        TransferLine = get_model("TransferLine")
        for line in await TransferLine.filter(transfer=pick.id).all():
            await line.update(done_qty=line.planned_qty if line.reservation_id else 0)
        pick = await Transfer.filter(id=pick.id).first()
        await pick.with_ctx(create_backorder=True, skip_validate_wizard=True).action_validate()
        await self._assert_dozens(pick, "validated")
        moved = await get_model("TransferMove").filter(transfer=pick.id).sum("quantity")
        self.assertAlmostEqual(moved, 5.0, places=3)
        self._assert_on_hand(await self._on_hand(warehouse.location_packing_id), 5.0, "Packing")

    async def test_a_waiting_pick_in_dozens_keeps_its_unit_when_stock_lands(self):
        Transfer = get_model("Transfer")
        warehouse, pick = await self._dozen_delivery("DZB", 0)
        await self._assert_dozens(pick, "confirmed")
        await self._stock(warehouse.location_stock, 5)
        pick = await Transfer.filter(id=pick.id).first()
        await pick.action_reserve_stock()
        await self._assert_dozens(pick, "reserved")
        TransferLine = get_model("TransferLine")
        for line in await TransferLine.filter(transfer=pick.id).all():
            await line.update(done_qty=line.planned_qty if line.reservation_id else 0)
        pick = await Transfer.filter(id=pick.id).first()
        await pick.with_ctx(create_backorder=True, skip_validate_wizard=True).action_validate()
        await self._assert_dozens(pick, "validated")
        moved = await get_model("TransferMove").filter(transfer=pick.id).sum("quantity")
        self.assertAlmostEqual(moved, 5.0, places=3)


    async def test_a_sibling_on_the_same_page_keeps_its_dozen(self):
        """Two lines of one Dozen demand, loaded together (one page). A write to the first
        that recalculates its stored fields (its pack count) must leave the SECOND line's
        unit alone: the page recalculated every row it held, the second line's Dozen was
        re-derived in memory to the product's Units, and the next write to that line saved
        it — 7/12 of a Dozen became 7/12 of a unit."""
        TransferLine = get_model("TransferLine")
        warehouse, pick = await self._dozen_delivery("DZP", 5, second_bin=7)
        await self._assert_dozens(pick, "confirmed")
        first, second = await TransferLine.filter(transfer=pick.id).order_by("id").all()
        await first.update(packaging_qty=0)
        # Any read settles the pending write: the flush recalculates the first line.
        await TransferLine.filter(transfer=pick.id).count()
        self.assertEqual(second.uom_id, self.dozen.id, "the untouched line was re-derived in memory")
        await second.update(done_qty=0)
        await self._assert_dozens(pick, "after writing the second line")

    async def test_a_dozen_picked_is_recorded_as_twelve_units(self):
        """A pick of 1 Dozen moves 12 units — and says so: the movement, its cost layers and
        its stock ledger entries all state 12 in the product's stock unit, not "12 Dozen"."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        warehouse, pick = await self._dozen_delivery("DZL", 12)
        for line in await TransferLine.filter(transfer=pick.id).all():
            await line.update(done_qty=line.planned_qty)
        pick = await Transfer.filter(id=pick.id).first()
        await pick.with_ctx(skip_validate_wizard=True).action_validate()
        await self.product.fetch_related("uom")
        unit = self.product.uom_id
        self.assertNotEqual(unit, self.dozen.id)
        moves = await get_model("TransferMove").filter(transfer=pick.id).all()
        self.assertEqual([(m.quantity, m.uom_id) for m in moves], [(12.0, unit)])
        layers = await get_model("CostLayer").filter(transfer_move=moves[0].id).values_list("uom", flat=True).all()
        self.assertTrue(layers)
        self.assertEqual(set(layers), {unit})
        ledger = await get_model("StockLedger").filter(transfer_move=moves[0].id).values_list("uom", flat=True).all()
        self.assertTrue(ledger)
        self.assertEqual(set(ledger), {unit})


    async def test_recomputing_one_line_leaves_its_neighbour_alone(self):
        """`recompute` of the first line's unit re-derives THAT line (to the product's
        Units); the second, loaded on the same page, keeps its Dozen — in memory, as an
        assigned relation, and once it is written."""
        TransferLine = get_model("TransferLine")
        warehouse, pick = await self._dozen_delivery("DZR", 5, second_bin=7)
        first, second = await TransferLine.filter(transfer=pick.id).order_by("id").all()
        await TransferLine.recompute([first], "uom")
        await self.product.fetch_related("uom")
        self.assertEqual(first.uom_id, self.product.uom_id, "the line asked for is re-derived")
        self.assertEqual(second.uom_id, self.dozen.id)
        self.assertEqual(second.uom.id, self.dozen.id, "nor is a unit assigned to it in memory")
        await second.update(done_qty=0)
        lines = await self._units(pick)
        self.assertEqual([u for _i, u, _q in lines], [self.product.uom_id, self.dozen.id])


class TestReturnBackorderStaysAReturn(MultiStepFlowBase):
    async def test_the_rest_of_a_vendor_return_still_goes_back_to_the_vendor(self):
        """A return of 2 to the vendor ships 1; the other follows as a backorder. That
        remainder is the same return: it goes to the vendor too, and validates — as a plain
        delivery it was refused ("Delivery moves should only go to customer or transit
        locations") and could never ship."""
        Transfer = get_model("Transfer")
        TransferType = get_model("TransferType")
        warehouse = await self._warehouse("RBO")
        await self._stock(warehouse.location_stock, 2)
        supplier = await get_model("Location").filter(location_type="Supplier").first()
        out_type = await TransferType.filter(code="RBO-OUT", warehouse=warehouse.id).first()
        ret = await self._transfer(warehouse, "RBO-OUT", 2, dest_location=supplier, is_return=True)
        await self._mark_done(ret, quantity=1)
        backorder = await Transfer.filter(backorder_of=ret.id).first()
        self.assertIsNotNone(backorder, "the unshipped unit follows as a backorder")
        self.assertTrue(backorder.is_return, "the remainder of a return is still a return")
        self.assertEqual(backorder.dest_location_id, supplier.id)
        done = await self._mark_done(backorder)
        self.assertEqual(done.state, "Done")
        self._assert_on_hand(await self._on_hand(warehouse.location_stock_id), 0.0, "Stock")
