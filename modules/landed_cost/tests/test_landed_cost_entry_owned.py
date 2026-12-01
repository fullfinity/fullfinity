# SPDX-License-Identifier: Apache-2.0
"""Guard: a landed cost's entries change only through the landed cost.

Cancel Entry on the capitalization entry took the cost out of the ledger while the cost
layers still carried it and the landed cost read Posted; cancelling its reversal by hand
booked the cost a second time behind a Cancelled landed cost.

Run: ./fullfinity-server -c config.yaml test --module landed_cost -k test_landed_cost_entry_owned
"""
from fullfinity.engine.base import get_model, UserError
from fullfinity.modules.landed_cost.tests.test_landed_cost_valuation import LandedCostValuationBase


class LandedCostEntryOwnedTest(LandedCostValuationBase):
    async def _entry(self, entry_id):
        return await get_model("JournalEntry").filter(id=entry_id).first()

    async def test_entries_are_refused_and_the_landed_cost_still_cancels(self):
        await self._variant("FIFO")
        receipt = await self._receive(10, 10.0)
        lc = await self._landed_cost(receipt, 50.0)
        lc = await get_model("LandedCost").filter(id=lc.id).first()
        entry = await self._entry(lc.journal_entry_id)
        self.assertEqual(entry.owner_count, 1)
        with self.assertRaises(UserError):
            await entry.action_cancel()
        self.assertEqual((await self._entry(lc.journal_entry_id)).state, "Posted")

        await lc.action_cancel()
        lc = await get_model("LandedCost").filter(id=lc.id).first()
        self.assertEqual(lc.state, "Cancelled")
        self.assertEqual(await self._gl(self.valuation), 100.0)
        reversal = await self._entry(lc.reversal_entry_id)
        self.assertEqual(reversal.owner_count, 1, "the reversal is the landed cost's too")
        with self.assertRaises(UserError):
            await reversal.action_cancel()
