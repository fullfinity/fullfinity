# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestCurrencyRevaluation(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        CurrencyRate = get_model("CurrencyRate")
        CompanyConfig = get_model("CompanyConfig")
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")

        sfx = str(uuid.uuid4())[:6]
        cls.usd = await Currency.filter(name="USD").first()
        cls.eur = await Currency.filter(name="EUR").include_archived().first()
        if not cls.eur:
            cls.eur = await Currency.create(name="EUR", symbol="€", rounding=0.01)
        cls.company = await Company.create(name=f"Reval Co {sfx}", currency=cls.usd.id)

        cls.receivable = await Account.create(name="AR", code=f"12-{sfx}", type="Receivable")
        cls.revenue = await Account.create(name="Rev", code=f"4-{sfx}", type="Income")
        cls.bank = await Account.create(name="Bank", code=f"1-{sfx}", type="Bank and Cash")
        cls.gain = await Account.create(name="FX Gain", code=f"7-{sfx}", type="Other Income")
        cls.loss = await Account.create(name="FX Loss", code=f"8-{sfx}", type="Expense")
        Mapping = get_model("AccountRoleMapping")
        await Mapping.set_account("currency_exchange_gain", cls.gain.id, cls.company.id)
        await Mapping.set_account("currency_exchange_loss", cls.loss.id, cls.company.id)

        seq = await Sequence.create(identifier=f"reval_misc_{sfx}", prefix="MISC-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.bank.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )

        # Historical EUR rate 1.0; a 100 EUR receivable booked at 100 USD.
        await CurrencyRate.create(currency=cls.eur.id, company=cls.company.id, date=date(2026, 1, 1), rate=1.0)
        entry = await JournalEntry.create(
            date=date(2026, 1, 1),
            journal=cls.journal.id,
            currency=cls.eur.id,
            state="Draft",
        )
        await JournalEntryLine.create(
            entry=entry,
            account=cls.receivable,
            debit=100.0,
            credit=0.0,
            currency=cls.eur,
            amount_currency=100.0,
            label="Invoice",
        )
        await JournalEntryLine.create(
            entry=entry,
            account=cls.revenue,
            debit=0.0,
            credit=100.0,
            currency=cls.eur,
            amount_currency=-100.0,
            label="Invoice",
        )
        await entry.post()

        # EUR strengthens to 1.2 by mid-year.
        await CurrencyRate.create(currency=cls.eur.id, company=cls.company.id, date=date(2026, 6, 30), rate=1.2)

    async def test_revaluation_posts_unrealized_gain_and_reversal(self):
        CurrencyRevaluation = get_model("CurrencyRevaluation")
        JournalEntry = get_model("JournalEntry")

        reval = await CurrencyRevaluation.create(
            date=date(2026, 6, 30),
            company=self.company,
            journal=self.journal,
        )
        await reval.action_revalue()

        reval = await CurrencyRevaluation.filter(id=reval.id).first()
        self.assertEqual(reval.state, "Posted")
        self.assertIsNotNone(reval.revaluation_entry_id)
        self.assertIsNotNone(reval.reversal_entry_id)

        # Receivable: 100 EUR × 1.2 = 120 vs 100 book → +20 unrealized gain.
        entry = await JournalEntry.filter(id=reval.revaluation_entry_id).prefetch_related("lines").first()
        gain_lines = [l for l in entry.lines if l.account_id == self.gain.id]
        ar_lines = [l for l in entry.lines if l.account_id == self.receivable.id]
        rev_lines = [l for l in entry.lines if l.account_id == self.revenue.id]

        self.assertEqual(len(gain_lines), 1)
        self.assertAlmostEqual(gain_lines[0].credit, 20.0, places=2)
        self.assertAlmostEqual(ar_lines[0].debit, 20.0, places=2)
        # P&L (revenue) account is NOT revalued.
        self.assertEqual(len(rev_lines), 0)

        # Reversal (next day) is the inverse: gain debited 20.
        reversal = await JournalEntry.filter(id=reval.reversal_entry_id).prefetch_related("lines").first()
        rev_gain = [l for l in reversal.lines if l.account_id == self.gain.id]
        self.assertAlmostEqual(rev_gain[0].debit, 20.0, places=2)
        # Both entries carry the revaluation's reference, so it finds them.
        self.assertEqual(entry.reference, reval.name)
        self.assertTrue((reversal.reference or "").startswith(reval.name))

    async def _eur_receivable(self, on, amount, contact=None):
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = await JournalEntry.create(date=on, journal=self.journal.id, currency=self.eur.id, state="Draft")
        await JournalEntryLine.create(
            entry=entry, account=self.receivable, debit=amount, credit=0.0, currency=self.eur,
            amount_currency=amount, label="Invoice", contact=contact.id if contact else None,
        )
        await JournalEntryLine.create(
            entry=entry, account=self.revenue, debit=0.0, credit=amount, currency=self.eur,
            amount_currency=-amount, label="Invoice",
        )
        await entry.post()

    async def test_back_dated_revaluation_ignores_later_entries_and_names_the_contact(self):
        """Revalued on 30 June: a receivable booked in September did not exist yet. A
        receivable booked in March for a customer is revalued on that customer."""
        CurrencyRevaluation = get_model("CurrencyRevaluation")
        JournalEntry = get_model("JournalEntry")
        customer = await get_model("Contact").create(name="Reval Customer")
        await self._eur_receivable(date(2026, 3, 1), 50.0, contact=customer)
        await self._eur_receivable(date(2026, 9, 1), 500.0, contact=customer)

        reval = await CurrencyRevaluation.create(date=date(2026, 6, 30), company=self.company, journal=self.journal)
        await reval.action_revalue()
        reval = await CurrencyRevaluation.filter(id=reval.id).first()
        entry = await JournalEntry.filter(id=reval.revaluation_entry_id).prefetch_related("lines").first()
        ar_lines = {l.contact_id: l for l in entry.lines if l.account_id == self.receivable.id}

        # Contact-less fixture: 100 EUR × (1.2 − 1.0) = 20. The customer's March 50 EUR:
        # 10 — not 110, which counting the September 500 EUR (booked at 500, "worth" 600)
        # would have produced from a balance that did not exist on the revaluation date.
        self.assertAlmostEqual(ar_lines[None].debit, 20.0, places=2)
        self.assertAlmostEqual(ar_lines[customer.id].debit, 10.0, places=2)
        self.assertEqual(set(ar_lines), {None, customer.id})

    async def test_cannot_revalue_twice(self):
        from fullfinity.engine.base import UserError

        CurrencyRevaluation = get_model("CurrencyRevaluation")
        reval = await CurrencyRevaluation.create(
            date=date(2026, 6, 30),
            company=self.company,
            journal=self.journal,
        )
        await reval.action_revalue()
        with self.assertRaises(UserError):
            await reval.action_revalue()

    async def test_revaluation_entries_are_refused_from_the_entry(self):
        """Cancelling the revaluation or its reversal alone leaves an unrealized gain that
        never reverses (or reverses twice); both belong to the revaluation."""
        from fullfinity.engine.base import UserError

        CurrencyRevaluation = get_model("CurrencyRevaluation")
        JournalEntry = get_model("JournalEntry")
        reval = await CurrencyRevaluation.create(
            date=date(2026, 6, 30), company=self.company, journal=self.journal,
        )
        await reval.action_revalue()
        reval = await CurrencyRevaluation.filter(id=reval.id).first()
        for entry_id in (reval.revaluation_entry_id, reval.reversal_entry_id):
            entry = await JournalEntry.filter(id=entry_id).first()
            self.assertEqual(entry.owner_count, 1)
            with self.assertRaises(UserError):
                await entry.action_cancel()
            self.assertEqual((await JournalEntry.filter(id=entry_id).first()).state, "Posted")

    async def test_bank_in_company_currency_is_not_revalued(self):
        """A euro receipt banked into an account kept in the company's currency carries its
        euro amount on the line, but the account holds dollars: it has no exposure and is
        never revalued. The same receipt in a bank kept in euros is."""
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        CurrencyRevaluation = get_model("CurrencyRevaluation")
        sfx = str(uuid.uuid4())[:6]
        home_bank = await Account.create(name="Home Bank", code=f"10-{sfx}", type="Bank and Cash")
        euro_bank = await Account.create(name="Euro Bank", code=f"11-{sfx}", type="Bank and Cash")
        for name, account, currency in (("Home", home_bank, None), ("Euro", euro_bank, self.eur.id)):
            seq = await Sequence.create(identifier=f"reval_bank_{name}_{sfx}", prefix=f"{name}-", size=4, next_number=1)
            await Journal.create(
                name=f"{name} Bank {sfx}", type="Bank", default_account=account.id,
                company=self.company.id, currency=currency, numbering_sequence=seq.id,
            )
        entry = await JournalEntry.create(date=date(2026, 2, 1), journal=self.journal.id, currency=self.eur.id, state="Draft")
        for account, debit, credit, amount in (
            (home_bank, 50.0, 0.0, 50.0), (euro_bank, 50.0, 0.0, 50.0), (self.revenue, 0.0, 100.0, -100.0),
        ):
            await JournalEntryLine.create(
                entry=entry, account=account, debit=debit, credit=credit, currency=self.eur,
                amount_currency=amount, label="Euro receipts",
            )
        await entry.post()

        reval = await CurrencyRevaluation.create(date=date(2026, 6, 30), company=self.company, journal=self.journal)
        await reval.action_revalue()
        reval = await CurrencyRevaluation.filter(id=reval.id).first()
        posted = await JournalEntry.filter(id=reval.revaluation_entry_id).prefetch_related("lines").first()
        self.assertFalse([l for l in posted.lines if l.account_id == home_bank.id])
        euro = [l for l in posted.lines if l.account_id == euro_bank.id]
        self.assertEqual(len(euro), 1)
        self.assertAlmostEqual(euro[0].debit, 10.0, places=2)  # 50 EUR × 1.2 = 60 vs 50
