# SPDX-License-Identifier: Apache-2.0
"""The Allocation screen: what each waiting order holds, is promised and lacks — and the two
ways to change it, Assign and Take From.

Its figures are stored on the demand row so the screen can filter on "Short"; a stored
figure that stops following the reservations it summarises would be a wrong screen with no
error, so the tests here move stock and read the row back.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase

from fullfinity.modules.inventory.tests.test_supply_assignment import _Arrivals


class TestTheRowFollowsTheStock(_Arrivals):
    async def _row(self, transfer):
        return await get_model("TransferPlan").filter(transfer=transfer.id).first()

    async def test_short_then_promised_then_reserved(self):
        demand = await self._transfer("out", 10)
        row = await self._row(demand)
        self.assertEqual((row.allocation_held, row.allocation_incoming, row.allocation_short, row.allocation_status),
                         (0, 0, 10, "Short"))

        receipt = await self._transfer("in", 10)
        await get_model("SupplyAssignment").assign(row, 4, supply_transfer=receipt)
        row = await self._row(demand)
        self.assertEqual((row.allocation_incoming, row.allocation_short, row.allocation_status), (4, 6, "Partial"))

        await self._receive(receipt, 10)
        row = await self._row(demand)
        self.assertEqual((row.allocation_held, row.allocation_incoming, row.allocation_short, row.allocation_status),
                         (10, 0, 0, "Reserved"))

        await demand.action_unreserve_stock()
        row = await self._row(demand)
        self.assertEqual((row.allocation_held, row.allocation_status), (0, "Short"), "a release left the row stale")


class TestPriorityFromTheList(_Arrivals):
    async def test_raising_priority_moves_the_order_and_its_row_follows(self):
        demand = await self._transfer("out", 5)
        plan = await self._plan(demand)
        await plan.action_raise_priority()
        transfer = await get_model("Transfer").filter(id=demand.id).first()
        self.assertEqual(transfer.priority, 1, "the priority belongs to the transfer")
        self.assertEqual((await self._plan(demand)).priority, 1, "the row's sort key went stale")
        await (await self._plan(demand)).action_lower_priority()
        self.assertEqual((await self._plan(demand)).priority, 0)


class TestAssignAndTake(_Arrivals):
    async def test_assign_from_stock_reserves_and_says_how_much(self):
        demand = await self._transfer("out", 10)
        await get_model("StockLevel").update_quantity(product_variant=self.variant, location=self.stock, quantity_change=6)
        Wizard = get_model("AllocationAssignWizard")
        wizard = await Wizard.new(await Wizard._default_get({"default_demand": (await self._plan(demand)).id}))
        self.assertEqual(wizard.quantity, 10, "the wizard did not offer what is short")
        result = await wizard.action_assign()
        self.assertEqual(await self._held(demand), 6)
        self.assertEqual(result["color"], "orange", "a partial assignment was reported as complete")

    async def test_take_from_moves_what_the_other_order_holds(self):
        await get_model("StockLevel").update_quantity(product_variant=self.variant, location=self.stock, quantity_change=10)
        holder = await self._transfer("out", 10, due_in_days=1)
        wanting = await self._transfer("out", 10, due_in_days=9)
        self.assertEqual((await self._held(holder), await self._held(wanting)), (10, 0))

        Wizard = get_model("AllocationTakeWizard")
        wizard = await Wizard.new({"demand": (await self._plan(wanting)).id, "donor": holder.id, "quantity": 4})
        await wizard.action_take()

        self.assertEqual((await self._held(holder), await self._held(wanting)), (6, 4))

    async def test_take_from_moves_a_promise_when_nothing_is_on_the_shelf(self):
        receipt = await self._transfer("in", 10)
        holder = await self._transfer("out", 10)
        wanting = await self._transfer("out", 10)
        SupplyAssignment = get_model("SupplyAssignment")
        await SupplyAssignment.assign(await self._plan(holder), 10, supply_transfer=receipt)

        Wizard = get_model("AllocationTakeWizard")
        wizard = await Wizard.new({"demand": (await self._plan(wanting)).id, "donor": holder.id, "quantity": 3})
        await wizard.action_take()

        await self._receive(receipt, 10)
        self.assertEqual((await self._held(holder), await self._held(wanting)), (7, 3))

    async def test_clear_assignments_withdraws_only_what_was_assigned_by_hand(self):
        receipt = await self._transfer("in", 10)
        demand = await self._transfer("out", 10)
        plan = await self._plan(demand)
        SupplyAssignment = get_model("SupplyAssignment")
        await SupplyAssignment.assign(plan, 3, supply_transfer=receipt)
        await SupplyAssignment.assign(plan, 2, basis="To Order", supply_transfer=receipt)
        await plan.action_clear_assignments()
        left = await SupplyAssignment.filter(demand=plan.id, state="Assigned").all()
        self.assertEqual([(a.basis, a.quantity) for a in left], [("To Order", 2)])


class TestTheDoors(_Arrivals):
    async def test_a_receipt_counts_the_orders_waiting_on_what_it_brings(self):
        await self._transfer("out", 5)
        await self._transfer("out", 5)
        receipt = await self._transfer("in", 10)
        receipt = await get_model("Transfer").filter(id=receipt.id).first()
        await receipt.compute_allocation_count()
        self.assertEqual(receipt.allocation_count, 2)
        action = await receipt.action_view_allocation()
        self.assertIn("product_variant__in", str(action))

    async def test_the_screen_and_the_counts_mean_the_same_demand(self):
        action = await get_model("WindowAction").filter(identifier="allocation_action").first()
        expected = get_model("TransferPlan").allocation_demand_q()
        TransferPlan = get_model("TransferPlan")
        by_action = set(await TransferPlan.filter(eval(action.global_filter, {"Q": Q})).values_list("id", flat=True).all())
        by_code = set(await TransferPlan.filter(expected).values_list("id", flat=True).all())
        self.assertEqual(by_action, by_code, "the Allocation action and allocation_demand_q() disagree")
