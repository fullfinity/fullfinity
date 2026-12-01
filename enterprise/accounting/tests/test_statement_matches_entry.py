# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A bank line can be matched to the entry that moved the money when no payment did.

A till's card takings reach the bank through the register's session close, and salaries through
the payroll run's payment entry — neither is a Payment. Bank reconciliation only ever offered
payments, so those statement lines could never be matched and a statement holding them could
never be marked reconciled; categorizing them instead would have booked the money a second
time. Found by the simulated-company run (tests/simulated_company.py).

Run:
    ./fullfinity-server -c config.yaml test --module accounting -k test_statement_matches_entry
"""
from datetime import date

from fullfinity.engine.base import UserError, get_model
from fullfinity.enterprise.accounting.tests.test_outstanding_funds import OutstandingFundsBase


class TestStatementMatchesEntry(OutstandingFundsBase):
    async def _takings(self, amount):
        """Money into the bank booked by an entry of its own (as a till's close books it)."""
        misc = await get_model("Journal").filter(company=self.company.id, type="Miscellaneous").first()
        if misc is None:
            misc = self.sale_journal
        entry = (await get_model("JournalEntry").create(
            date=date.today(), journal=misc.id, state="Draft", reference="Card takings"))[0]
        await get_model("JournalEntryLine").create([
            {"entry": entry.id, "account": self.bank.id, "debit": amount, "credit": 0.0, "label": "Card"},
            {"entry": entry.id, "account": self.income.id, "debit": 0.0, "credit": amount, "label": "Sales"},
        ])
        await entry.post()
        return entry

    async def _statement(self, amount):
        stmt = (await get_model("BankStatement").create(
            name="BS-E1", journal=self.bank_journal.id, company=self.company.id, currency=self.usd.id,
            date_from=date.today(), date_to=date.today(), opening_balance=0.0))[0]
        line = (await get_model("BankStatementLine").create(
            statement=stmt.id, date=date.today(), description="Card settlement", amount=amount,
            currency=self.usd.id, company=self.company.id))[0]
        return stmt, line

    async def test_auto_match_pairs_the_line_with_its_entry(self):
        entry = await self._takings(321.45)
        stmt, line = await self._statement(321.45)
        recon = await get_model("BankReconciliationData").new(
            {"journal": self.bank_journal.id, "company": self.company.id,
             "date_from": date.today(), "date_to": date.today()})
        result = await recon.action_auto_match()
        self.assertGreaterEqual(result["matched"], 1)

        line = await get_model("BankStatementLine").filter(id=line.id).first()
        self.assertEqual(line.status, "Matched")
        self.assertEqual(line.matched_entry_id, entry.id)
        self.assertIsNone(line.entry_id, "matching must post nothing of its own")

        stmt = await get_model("BankStatement").filter(id=stmt.id).first()
        await stmt.action_start_processing()
        await stmt.action_mark_reconciled()
        stmt = await get_model("BankStatement").filter(id=stmt.id).first()
        self.assertEqual(stmt.state, "Reconciled")

        # Unmatching drops the link and leaves the entry as it was.
        stmt.state = "Processing"
        await stmt.save()
        await line.action_unmatch()
        line = await get_model("BankStatementLine").filter(id=line.id).first()
        self.assertEqual(line.status, "Unmatched")
        self.assertIsNone(line.matched_entry_id)
        entry = await get_model("JournalEntry").filter(id=entry.id).first()
        self.assertEqual(entry.state, "Posted")

    async def test_amount_must_agree(self):
        entry = await self._takings(100.0)
        _stmt, line = await self._statement(99.0)
        with self.assertRaises(UserError):
            await line.match_to_entry(entry.id)

    async def test_an_entry_is_matched_once(self):
        entry = await self._takings(50.0)
        _stmt, first = await self._statement(50.0)
        await first.match_to_entry(entry.id)
        second = (await get_model("BankStatementLine").create(
            statement=first.statement_id, date=date.today(), description="Again", amount=50.0,
            currency=self.usd.id, company=self.company.id))[0]
        with self.assertRaises(UserError):
            await second.match_to_entry(entry.id)


class TestForeignPaymentAutoMatch(OutstandingFundsBase):
    async def test_a_euro_payment_into_a_dollar_bank_is_auto_matched(self):
        """The bank shows the dollars it credited, not the payment's euros: auto-match must
        compare like with like."""
        if not self.eur:
            self.skipTest("EUR not available")
        payment = (await get_model("Payment").create(
            type="Receive", date=date.today(), contact=self.customer.id, journal=self.bank_journal.id,
            company=self.company.id, total_amount=100.0, currency=self.eur.id, exchange_rate=1.10))[0]
        await payment.post()
        payment = await get_model("Payment").filter(id=payment.id).first()
        stmt = (await get_model("BankStatement").create(
            name="BS-FX", journal=self.bank_journal.id, company=self.company.id, currency=self.usd.id,
            date_from=date.today(), date_to=date.today(), opening_balance=0.0))[0]
        line = (await get_model("BankStatementLine").create(
            statement=stmt.id, date=date.today(), description="Deposit", amount=110.0,
            currency=self.usd.id, company=self.company.id))[0]
        recon = await get_model("BankReconciliationData").new(
            {"journal": self.bank_journal.id, "company": self.company.id,
             "date_from": date.today(), "date_to": date.today()})
        await recon.action_auto_match()
        line = await get_model("BankStatementLine").filter(id=line.id).first()
        self.assertEqual(line.status, "Matched")
        self.assertEqual(line.payment_id, payment.id)


class TestLegacyOutstandingAccount(OutstandingFundsBase):
    async def test_an_unapplied_payment_matches_without_touching_the_receivable(self):
        """A journal whose Outstanding Receipts is the receivable (how companies used to be
        created): matching a customer's unapplied payment on the statement must not try to
        clear that receivable into the bank."""
        await self.bank_journal.update(payment_debit_account=self.receivable.id)
        payment = (await get_model("Payment").create(
            type="Receive", date=date.today(), contact=self.customer.id, journal=self.bank_journal.id,
            company=self.company.id, total_amount=75.0, currency=self.usd.id))[0]
        await payment.post()
        stmt = (await get_model("BankStatement").create(
            name="BS-LG", journal=self.bank_journal.id, company=self.company.id, currency=self.usd.id,
            date_from=date.today(), date_to=date.today(), opening_balance=0.0))[0]
        line = (await get_model("BankStatementLine").create(
            statement=stmt.id, date=date.today(), description="Deposit", amount=75.0,
            currency=self.usd.id, company=self.company.id))[0]
        await line.match_to_payment(payment.id)
        line = await get_model("BankStatementLine").filter(id=line.id).first()
        self.assertEqual(line.status, "Matched")
        # Whatever the match posted, it never touched the receivable: the customer's
        # unapplied 75 is still open there.
        if line.entry_id:
            touched = await get_model("JournalEntryLine").filter(
                entry=line.entry_id, account__type="Receivable").count()
            self.assertEqual(touched, 0)
        payment = await get_model("Payment").filter(id=payment.id).first()
        open_ar = await get_model("JournalEntryLine").filter(
            entry=payment.entry_id, account__type="Receivable").sum("amount_residual")
        self.assertAlmostEqual(abs(float(open_ar)), 75.0, places=2)
