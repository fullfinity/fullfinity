# SPDX-License-Identifier: Apache-2.0
"""Producing part of an order holds components for the balance exactly once.

Producing less than the order's quantity finishes the order at what was made and raises a
backorder order for the rest, which supplies its own components when it is confirmed. The
component picking of the first order used to be validated with its default backorder on,
so it ALSO left a picking for the balance — Ready, reserving the same components a second
time, linked to an order already Done. Nothing raised; stock simply looked short.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k "test_partial_production"
"""

from fullfinity.engine.base import get_model
from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase


class TestPartialProduction(MRPTestBase):

    async def _reserved(self, variant):
        levels = await get_model("StockLevel").filter(
            product_variant=variant.id, location=self.stock_location.id).all()
        await levels.hydrate_calculated_fields(only_fields={"reserved_quantity"})
        return sum(level.reserved_quantity for level in levels)

    async def test_balance_is_reserved_once_by_the_backorder(self):
        MO = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=4.0)
        # BOM: 2 A + 3 B per unit.
        self.assertAlmostEqual(await self._reserved(self.comp_a_variant), 8.0)

        await self._produce(mo, 1.0)

        mo = await MO.filter(id=mo.id).get()
        self.assertEqual(mo.state, "Done")
        self.assertAlmostEqual(mo.qty_produced, 1.0)

        leftovers = await get_model("Transfer").filter(
            backorder_of=mo.picking_transfer_id, state__nin=["Done", "Cancelled"]).all()
        self.assertEqual(len(leftovers), 0, "the first order's picking left a backorder holding stock")

        backorder = await MO.filter(backorder_of=mo.id).get()
        self.assertAlmostEqual(backorder.quantity, 3.0)
        self.assertEqual(backorder.state, "Confirmed")
        # Only the backorder's own demand is held: 3 units x 2 A, 3 units x 3 B.
        self.assertAlmostEqual(await self._reserved(self.comp_a_variant), 6.0)
        self.assertAlmostEqual(await self._reserved(self.comp_b_variant), 9.0)

    async def test_split_moves_demand_not_just_lines(self):
        """Splitting an order shrinks what it is owed. Only its reservation lines used to
        shrink: the Components tab kept the full quantity and the reservation held it, and
        confirming the split-off order reserved its share a second time."""
        MO = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=4.0)
        await mo.split_off(2.0)

        mo = await MO.filter(id=mo.id).get()
        self.assertAlmostEqual(mo.quantity, 2.0)
        plans = await get_model("TransferPlan").filter(transfer=mo.picking_transfer_id).all()
        by_variant = {plan.product_variant_id: plan.quantity for plan in plans}
        self.assertAlmostEqual(by_variant[self.comp_a_variant.id], 4.0)
        self.assertAlmostEqual(by_variant[self.comp_b_variant.id], 6.0)
        self.assertAlmostEqual(await self._reserved(self.comp_a_variant), 4.0)

        other = await MO.filter(origin=mo.name, state="Draft").get()
        self.assertAlmostEqual(other.quantity, 2.0)
        await other.action_confirm()
        self.assertAlmostEqual(await self._reserved(self.comp_a_variant), 8.0)

    async def test_split_asks_how_much_to_split_off(self):
        """Split used to halve the order without asking. It now opens the Split panel,
        which suggests half and splits off whatever the planner says."""
        MO = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=5.0)

        action = await mo.action_split()
        self.assertEqual(action["type"], "wizard")
        self.assertEqual(action["model"], "SplitOrderWizard")

        wizard = await get_model("SplitOrderWizard").new({}, ctx=action["ctx"])
        self.assertGreater(wizard.split_qty, 0.0)
        self.assertLess(wizard.split_qty, 5.0)
        self.assertAlmostEqual(wizard.keep_qty, 5.0 - wizard.split_qty)

        wizard.split_qty = 1.0
        await wizard.on_split_qty_change()
        self.assertAlmostEqual(wizard.keep_qty, 4.0)
        await wizard.action_split()

        mo = await MO.filter(id=mo.id).get()
        self.assertAlmostEqual(mo.quantity, 4.0)
        other = await MO.filter(origin=mo.name, state="Draft").get()
        self.assertAlmostEqual(other.quantity, 1.0)

    async def test_split_refuses_the_whole_order(self):
        from fullfinity.engine.base import UserError
        mo = await self._create_and_confirm_mo(quantity=5.0)
        with self.assertRaises(UserError):
            await mo.split_off(5.0)

    async def test_lowering_the_quantity_rescales_the_components(self):
        """The Produce panel opens on the whole remaining quantity. Lowering it used to
        leave every component consuming for the whole order, so a part run used up the
        parts for units it did not make."""
        mo = await self._create_and_confirm_mo(quantity=4.0)
        await mo.action_start()
        wizard = await get_model("ProduceWizard").new({}, ctx={"active_id": mo.id})
        await wizard.fetch_related("component_lines")
        by_variant = {row.product_variant_id: row.to_consume for row in wizard.component_lines}
        self.assertAlmostEqual(by_variant[self.comp_a_variant.id], 8.0)

        wizard.quantity = 1.0
        await wizard.on_quantity_change()
        await wizard.fetch_related("component_lines")
        by_variant = {row.product_variant_id: row.to_consume for row in wizard.component_lines}
        self.assertAlmostEqual(by_variant[self.comp_a_variant.id], 2.0)
        self.assertAlmostEqual(by_variant[self.comp_b_variant.id], 3.0)
