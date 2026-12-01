# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Money received on its own, left unmatched over a month end, matched after it.

A dinar company invoices 1.00 EUR at 0.4105 (0.411 BHD). The customer sends 0.50 EUR, booked
at that day's 0.4150 (0.208) and left unmatched; the month end revalues the customer at 0.4200
(0.50 EUR still open: 0.210 against a carried 0.411 − 0.208 = 0.203, so +0.007, reversed
the next day). The receipt is matched today: a realised gain of 0.208 − 0.205 = 0.003.

- The product dates that match and its exchange difference on the day it is MATCHED. It used to
  date them back to the receipt, rewriting a month whose revaluation was already posted — the
  customer's balance at that month end no longer equalled 0.50 EUR at the month-end rate.
- The proof (tests/book_proofs.py `proof_fx_realisation`) rebuilds the revaluation with the
  receipt as an open line of its own and the realised difference from the match, and finds
  nothing; it reports a revaluation moved by two fils (its revaluation tolerance is half a
  fils per document in the group — two here, the invoice and the receipt).

Run:
    ./fullfinity-server -c config.yaml test --module accounting -k test_fx_proof_unapplied_receipt
"""
from datetime import date, timedelta

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.Q import Q

from fullfinity.modules.invoicing.tests.test_foreign_settlement_residue import ForeignSettlementBase
from fullfinity.modules.invoicing.tests.test_fx_realisation_proof import _book_proofs


class TestUnappliedReceiptOverMonthEnd(ForeignSettlementBase):
    async def _scenario(self):
        today = date.today()
        self.invoice_day, self.receipt_day, self.month_end = (
            today - timedelta(days=40), today - timedelta(days=35), today - timedelta(days=20))
        Rate = get_model("CurrencyRate")
        for day, rate in ((today - timedelta(days=60), 0.4105), (self.receipt_day, 0.4150),
                          (today - timedelta(days=25), 0.4200)):
            await Rate.create(currency=self.eur.id, company=self.company.id, date=day, rate=rate)
        Journal = get_model("Journal")
        misc = await Journal.create(
            name="Misc FX", type="Miscellaneous", default_account=self.bank.id, company=self.company.id,
            currency=self.bhd.id, numbering_sequence=(await get_model("Sequence").create(
                identifier=f"fxm_{self.company.id}", prefix=f"FXM{self.company.id}-", size=4, next_number=1)).id,
        )
        FinancialDocument = get_model("FinancialDocument")
        with as_company(self.company.id):
            invoice = await FinancialDocument.create(
                type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
                company=self.company.id, currency=self.eur.id, exchange_rate=0.4105,
                date=self.invoice_day, due_date=self.invoice_day,
            )
            await invoice.update(lines=[["create", {
                "description": "Service", "quantity": 1.0, "unit_price": 1.0, "account": self.income.id,
            }]])
            await invoice.post()
            receipt = await get_model("Payment").create(
                type="Receive", date=self.receipt_day, contact=self.customer.id, journal=self.bank_journal.id,
                company=self.company.id, total_amount=0.5, currency=self.eur.id, exchange_rate=0.4150,
            )
            receipt = await get_model("Payment").filter(id=receipt.id).first()
            await receipt.post()
            reval = await get_model("CurrencyRevaluation").create(
                date=self.month_end, company=self.company.id, journal=misc.id)
            await reval.action_revalue()
            self.reval = await get_model("CurrencyRevaluation").filter(id=reval.id).first()
            await receipt.apply_to_document(invoice)
        self.invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.receipt = receipt

    async def _prove(self):
        company = await get_model("Company").filter(id=self.company.id).prefetch_related("currency").first()
        with as_company(company.id):
            return await _book_proofs().proof_fx_realisation(company, date.today(), True)

    async def test_the_match_is_dated_when_it_is_made(self):
        await self._scenario()
        gain = await get_model("JournalEntryLine").filter(
            Q(account=self.gain.id) & ~Q(entry=self.reval.revaluation_entry_id)
            & ~Q(entry=self.reval.reversal_entry_id)
        ).prefetch_related("entry").all()
        self.assertEqual([(round(l.credit - l.debit, 6), l.entry.date) for l in gain], [(0.003, date.today())])
        # The month end still reads what it was revalued to: 0.50 EUR open × 0.4200 = 0.210.
        lines = await get_model("JournalEntryLine").filter(
            Q(account=self.receivable.id) & Q(contact=self.customer.id) & Q(entry__state="Posted")
            & Q(entry__date__lte=self.month_end)
        ).all()
        self.assertEqual(round(sum(l.debit - l.credit for l in lines), 6), 0.21)

    async def test_the_proof_finds_nothing(self):
        await self._scenario()
        self.assertEqual(await self._prove(), [])

    async def test_a_revaluation_two_fils_off_is_reported(self):
        await self._scenario()
        line = await get_model("JournalEntryLine").filter(
            entry=self.reval.revaluation_entry_id, account=self.receivable.id
        ).first()
        await env_ctx.get().execute_sql(
            "UPDATE journalentryline SET debit = debit + 0.002 WHERE id = $1", line.id
        )
        found = await self._prove()
        self.assertTrue(any("Revaluation" in item["subject"] and "revaluation" in item["subject"]
                            for item in found), found)
