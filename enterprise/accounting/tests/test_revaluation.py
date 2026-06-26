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
        cls.eur = await Currency.filter(name="EUR").first()
        if not cls.eur:
            cls.eur = await Currency.create(name="EUR", symbol="€", rounding=0.01)
        cls.company = await Company.create(name=f"Reval Co {sfx}", currency=cls.usd.id)

        cls.receivable = await Account.create(name="AR", code=f"12-{sfx}", type="Receivable")
        cls.revenue = await Account.create(name="Rev", code=f"4-{sfx}", type="Income")
        cls.bank = await Account.create(name="Bank", code=f"1-{sfx}", type="Bank and Cash")
        cls.gain = await Account.create(name="FX Gain", code=f"7-{sfx}", type="Other Income")
        cls.loss = await Account.create(name="FX Loss", code=f"8-{sfx}", type="Expense")
        await CompanyConfig.set_value("exchange_gain_account", cls.gain.id, cls.company.id)
        await CompanyConfig.set_value("exchange_loss_account", cls.loss.id, cls.company.id)

        seq = await Sequence.create(identifier=f"reval_misc_{sfx}", prefix="MISC/", size=4, next_number=1)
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
