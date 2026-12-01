# SPDX-License-Identifier: Apache-2.0
"""A transfer's demand rows (`TransferPlan`) are frozen with the transfer.

A Done or Cancelled transfer freezes (`Transfer._controlled_edits`), and its plans are owned
by it (`on_delete="CASCADE"`) — so they freeze with it, although `TransferPlan` declares no
rule of its own. Before, any inventory user could rewrite the product, the quantity or the
origin of a finished transfer's demand, from the generated form a row click opened.

Run as a real inventory role: the harness's ambient elevate() lifts every freeze.
"""

from fullfinity.engine.base import UserError

# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.modules.inventory.tests.test_pick_optimization import PickOptimizationBase


class TestTransferPlanFreezesWithTransfer(PickOptimizationBase):
    async def _plan(self, transfer):
        return await self.TransferPlan.filter(transfer=transfer.id).first()

    async def _transfer_in(self, state):
        variant = await self._variant(f"Plan Freeze {state}")
        loc = await self._bin(f"Plan Freeze {state} Bin")
        transfer = await self._delivery(variant, loc)
        await transfer.update(state=state)
        return transfer

    async def test_a_done_transfers_plan_refuses_an_edit(self):
        transfer = await self._transfer_in("Done")
        plan = await self._plan(transfer)
        async with self.act_as_role("inventory_user_group"):
            with self.assertRaises(UserError):
                await plan.update(quantity=9)
            with self.assertRaises(UserError):
                await plan.update(origin_model="SaleOrderLine", origin_id=1)
            with self.assertRaises(UserError):
                await plan.delete()

    async def test_a_cancelled_transfer_refuses_a_new_plan(self):
        transfer = await self._transfer_in("Cancelled")
        variant = await self._variant("Plan Freeze Added")
        async with self.act_as_role("inventory_user_group"):
            with self.assertRaises(UserError):
                await self.TransferPlan.create(transfer=transfer.id, product_variant=variant, quantity=1)

    async def test_a_draft_transfers_plan_stays_editable(self):
        transfer = await self._transfer_in("Draft")
        plan = await self._plan(transfer)
        async with self.act_as_role("inventory_user_group"):
            await plan.update(quantity=7)
        self.assertEqual((await self._plan(transfer)).quantity, 7)


class TestFreezeThroughARelation(PickOptimizationBase):
    """A rule that reads its owner's state (`Q(inventory_count__state__in=[…])`) is judged
    against the owner record. It used to read the relation's bare id, find no state, and
    freeze nothing — an In Progress count's lines took any edit."""

    async def test_a_counting_line_refuses_its_expected_quantity(self):
        from fullfinity.engine.base import get_model

        variant = await self._variant("Relation Freeze")
        loc = await self._bin("Relation Freeze Bin")
        count = (await get_model("InventoryCount").create(name="Relation Freeze", location=loc))[0]
        line = (await get_model("InventoryCountLine").create(
            inventory_count=count.id, product_variant=variant, expected_qty=1,
        ))[0]
        await count.update(state="In Progress")
        line = await get_model("InventoryCountLine").filter(id=line.id).first()
        async with self.act_as_role("inventory_manager_group"):
            with self.assertRaises(UserError):
                await line.update(expected_qty=99)
            # What the rule exempts — the count itself — is still written.
            await line.update(counted_qty=3)
        self.assertEqual((await get_model("InventoryCountLine").filter(id=line.id).first()).counted_qty, 3)
