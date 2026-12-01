# SPDX-License-Identifier: Apache-2.0
"""Producing part of an order on a multi-step warehouse hands its staged leftovers on.

A run's staging legs move its whole component quantity into Pre-Production; producing
part of it consumes only part, and the backorder for the balance used to stage the
whole balance again from stock — the leftovers stayed stranded in Pre-Production while
the same components were picked a second time. Now the backorder's staging legs move
only the shortfall (what is not already lying free where production takes it from),
and the step that consumes into production keeps the backorder's full bill quantity
rather than "whatever the leg before it moved".

Scoped to a manufacturing order's consuming leg: the chain rule everywhere else — a
follower moves what its predecessor moved — is pinned unchanged below for a two-step
delivery and a two-step receipt.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k "test_multi_step_partial_production"
"""

from fullfinity.engine.base import get_model
from fullfinity.modules.mrp.tests.test_multi_step_manufacturing import MultiStepManufacturingBase


class _PartialProductionChecks(MultiStepManufacturingBase):
    """BOM: 2 A + 3 B per unit; 100 of each in stock (MRPTestBase)."""

    STEPS = None  # "Two-Step" / "Three-Step"

    async def _plan_qty(self, transfer, variant):
        plans = await get_model("TransferPlan").filter(
            transfer=transfer.id, product_variant=variant.id).all()
        return sum(plan.quantity for plan in plans)

    async def _reserved_at(self, variant, location):
        levels = await get_model("StockLevel").filter(
            product_variant=variant.id, location=location.id).all()
        await levels.hydrate_calculated_fields(only_fields={"reserved_quantity"})
        return sum(level.reserved_quantity for level in levels)

    async def _stage(self, mo):
        """Validate every leg before the consuming one, in order."""
        chain = await self._chain(mo)
        for leg in chain[:-1]:
            await self._validate_leg(leg)
        return chain

    async def _run(self):
        if self.STEPS is None:
            self.skipTest("base class")
        MO = get_model("ManufacturingOrder")
        wh = await self._set_steps(components=self.STEPS)
        pre = wh.location_pre_production
        stock = wh.location_stock

        mo = await self._create_and_confirm_mo(quantity=4.0)
        await self._stage(mo)
        self.assertAlmostEqual(await self._qty_at(self.comp_a_variant, pre), 8.0)
        self.assertAlmostEqual(await self._qty_at(self.comp_b_variant, pre), 12.0)
        mo = await self._reload(mo)
        await mo.action_start()
        mo = await self._reload(mo)

        # Produce 1 of 4, using 4 A instead of the planned 2 (a part was spoiled), and
        # B as planned. Left staged: 4 A, 9 B.
        async def overuse_a(row):
            if row.product_variant.id == self.comp_a_variant.id:
                await row.update(to_consume=4.0)
        await self._produce_via_wizard(mo, 1.0, row_editor=overuse_a)
        self.assertAlmostEqual(await self._qty_at(self.comp_a_variant, pre), 4.0)
        self.assertAlmostEqual(await self._qty_at(self.comp_b_variant, pre), 9.0)

        backorder = await MO.filter(backorder_of=mo.id).get()
        self.assertAlmostEqual(backorder.quantity, 3.0)
        chain = await self._chain(backorder)
        consuming = chain[-1]

        # The consuming step keeps the backorder's full bill: 3 x 2 A, 3 x 3 B.
        self.assertAlmostEqual(await self._plan_qty(consuming, self.comp_a_variant), 6.0)
        self.assertAlmostEqual(await self._plan_qty(consuming, self.comp_b_variant), 9.0)
        # The staging legs move only the shortfall: 2 A (6 needed, 4 staged), no B.
        for leg in chain[:-1]:
            self.assertAlmostEqual(await self._plan_qty(leg, self.comp_a_variant), 2.0)
            self.assertAlmostEqual(await self._plan_qty(leg, self.comp_b_variant), 0.0)

        # Nothing reserved twice: stock holds only the shortfall the backorder's pick will
        # move, and the staged leftovers it was netted against are held for it already.
        self.assertAlmostEqual(await self._reserved_at(self.comp_a_variant, stock), 2.0)
        self.assertAlmostEqual(await self._reserved_at(self.comp_b_variant, stock), 0.0)
        self.assertAlmostEqual(await self._reserved_at(self.comp_a_variant, pre), 4.0)
        self.assertAlmostEqual(await self._reserved_at(self.comp_b_variant, pre), 9.0)

        # The race: a second order for the same components, confirmed before the
        # backorder's pick is validated, must NOT count those leftovers as free — it
        # stages its whole need (2 units: 4 A, 6 B).
        rival = await self._create_and_confirm_mo(quantity=2.0)
        rival_chain = await self._chain(rival)
        self.assertGreater(len(rival_chain), 1, "nothing is free, so the rival must stage")
        for leg in rival_chain[:-1]:
            self.assertAlmostEqual(await self._plan_qty(leg, self.comp_a_variant), 4.0)
            self.assertAlmostEqual(await self._plan_qty(leg, self.comp_b_variant), 6.0)
        self.assertAlmostEqual(await self._reserved_at(self.comp_a_variant, stock), 2.0 + 4.0)
        self.assertAlmostEqual(await self._reserved_at(self.comp_b_variant, stock), 6.0)
        self.assertAlmostEqual(await self._reserved_at(self.comp_a_variant, pre), 4.0)

        # Staging the shortfall leaves the consuming step at the full bill, reserved
        # against everything now in Pre-Production.
        await self._stage(backorder)
        consuming = await get_model("Transfer").filter(id=consuming.id).get()
        self.assertAlmostEqual(await self._plan_qty(consuming, self.comp_a_variant), 6.0)
        self.assertAlmostEqual(await self._plan_qty(consuming, self.comp_b_variant), 9.0)
        self.assertAlmostEqual(await self._reserved_at(self.comp_a_variant, pre), 6.0)
        self.assertAlmostEqual(await self._reserved_at(self.comp_b_variant, pre), 9.0)

        # Finishing the backorder consumes exactly its bill: Pre-Production ends empty, and
        # stock gave up 10 A (8 staged first + the 2 shortfall) and 12 B (staged once).
        backorder = await self._reload(backorder)
        await backorder.action_start()
        backorder = await self._reload(backorder)
        await self._produce_via_wizard(backorder, 3.0)
        backorder = await self._reload(backorder)
        self.assertEqual(backorder.state, "Done")
        self.assertAlmostEqual(await self._qty_at(self.comp_a_variant, pre), 0.0)
        self.assertAlmostEqual(await self._qty_at(self.comp_b_variant, pre), 0.0)
        # The rival's components have not been staged yet; only it holds stock now.
        self.assertAlmostEqual(await self._qty_at(self.comp_a_variant, stock), 100.0 - 10.0)
        self.assertAlmostEqual(await self._qty_at(self.comp_b_variant, stock), 100.0 - 12.0)
        self.assertAlmostEqual(await self._reserved_at(self.comp_a_variant, stock), 4.0)
        self.assertAlmostEqual(await self._reserved_at(self.comp_b_variant, stock), 6.0)


class TestTwoStepPartialProduction(_PartialProductionChecks):
    STEPS = "Two-Step"

    async def test_backorder_takes_the_staged_leftovers(self):
        await self._run()


class TestThreeStepPartialProduction(_PartialProductionChecks):
    STEPS = "Three-Step"

    async def test_backorder_takes_the_staged_leftovers(self):
        await self._run()


from fullfinity.modules.inventory.tests.test_multi_step_flows import MultiStepFlowBase  # noqa: E402


class TestOtherChainsUnchanged(MultiStepFlowBase):
    """With Manufacturing installed, every chain that is NOT a manufacturing order's
    consuming leg still moves exactly what its predecessor moved."""

    async def _demand(self, transfer):
        plans = await get_model("TransferPlan").filter(transfer=transfer.id).all()
        return sum(plan.quantity for plan in plans)

    async def test_two_step_receipt_still_stores_what_arrived(self):
        warehouse = await self._warehouse("MRPIN", reception_steps="Two-Step")
        receipt = await self._transfer(warehouse, "MRPIN-IN", 10)
        receipt = await self._mark_done(receipt, quantity=4)
        store = await self._next_leg(receipt)
        self.assertAlmostEqual(await self._demand(store), 4.0)

    async def test_two_step_delivery_still_ships_what_was_picked(self):
        Transfer = get_model("Transfer")
        warehouse = await self._warehouse("MRPOUT", delivery_steps="Two-Step")
        await self._stock(warehouse.location_stock, 10)
        customer = await get_model("Location").filter(location_type="Customer").first()
        shipment = await self._transfer(warehouse, "MRPOUT-OUT", 8, dest_location=customer)
        pick = await Transfer.filter(
            warehouse=warehouse.id, source_location=warehouse.location_stock_id,
            id__neq=shipment.id).first()
        await self._mark_done(pick, quantity=5)
        shipment = await Transfer.filter(id=shipment.id).get()
        self.assertAlmostEqual(await self._demand(shipment), 5.0)
