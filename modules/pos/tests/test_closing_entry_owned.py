# SPDX-License-Identifier: Apache-2.0
"""Guard: a register session's closing entry cannot be cancelled from the journal entry.

It was: Cancel Entry on the entry form took the session's takings out of the books while the
session stayed Closed and its counted/expected figures still claimed them. A closed session
has no undo, so the entry is simply not the user's to cancel.

Run: ./fullfinity-server -c config.yaml test --module pos -k test_closing_entry_owned
"""
from fullfinity.engine.base import get_model, UserError
from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase


class ClosingEntryOwnedTest(PosTestBase):
    async def test_the_closing_entry_is_refused_from_the_entry(self):
        product, variant = await self._make_product(50.0)
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=100.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=50.0)
        await sale.add_tender(self.cash_tender, 50.0)
        await sale.action_finalize()
        await session.action_close(counted_cash=150.0)
        session = await self.RegisterSession.filter(id=session.id).first()
        self.assertTrue(session.entry_id)

        entry = await get_model("JournalEntry").filter(id=session.entry_id).first()
        self.assertEqual(entry.owner_count, 1, "Cancel Entry would show on the closing entry")
        with self.assertRaises(UserError):
            await entry.action_cancel()
        entry = await get_model("JournalEntry").filter(id=session.entry_id).first()
        self.assertEqual(entry.state, "Posted")
