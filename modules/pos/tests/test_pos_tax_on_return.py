# SPDX-License-Identifier: Apache-2.0
"""What the till charged as tax reaches the tax return.

The shift close booked the session's tax to the tax accounts by account alone. The tax return
(and every statutory box built from it) reads a journal item's `tax` and `tax_base`, so every
sale rung up at a register was missing from the return — the tax was in the ledger and never
declared. Found by the simulated-company book proofs (tests/book_proofs.py, `tax`).

Run:
    ./fullfinity-server -c config.yaml test --module pos -k test_pos_tax_on_return
"""
from datetime import date

from fullfinity.engine.base import get_model

from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase


class TestPosTaxOnReturn(PosTestBase):
    async def test_closed_session_tax_is_declared(self):
        tax = await self._make_tax(10.0, "Exclusive")
        _product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        register = await self._make_register()

        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=100.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=2, unit_price=50.0)
        await sale.add_tender(self.cash_tender, 110.0)
        await sale.action_finalize()
        await session.action_close(counted_cash=210.0)

        session = await self.RegisterSession.filter(id=session.id).first()
        tax_lines = await get_model("JournalEntryLine").filter(entry=session.entry_id, account=self.tax_account.id).all()
        self.assertEqual(len(tax_lines), 1)
        self.assertEqual(tax_lines[0].tax_id, tax.id)
        self.assertAlmostEqual(tax_lines[0].credit, 10.0, places=2)
        self.assertAlmostEqual(tax_lines[0].tax_base, 100.0, places=2)

        today = date.today()
        wizard = await get_model("TaxReturnWizard").new(
            {"date_from": today, "date_to": today, "company": self.company.id})
        positions = [p for p in await wizard._tax_positions() if p["tax"].id == tax.id]
        self.assertEqual(len(positions), 1)
        self.assertAlmostEqual(positions[0]["tax_amount"], 10.0, places=2)
        self.assertAlmostEqual(positions[0]["base"], 100.0, places=2)
        self.assertEqual(positions[0]["side"], "Sale")
