import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class BudgetTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        sfx = str(uuid.uuid4())[:6]
        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"Budget Co {sfx}", currency=cls.usd.id)
        cls.expense = await Account.create(name="Marketing", code=f"6-{sfx}", type="Expense")
        cls.bank = await Account.create(name="Bank", code=f"1-{sfx}", type="Bank and Cash")
        seq = await Sequence.create(identifier=f"bud_misc_{sfx}", prefix="MISC/", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.bank.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )

    async def _cost_center(self):
        return await get_model("CostCenter").create(
            name="Marketing",
            code=f"CC-{uuid.uuid4().hex[:5]}",
            company=self.company,
            currency=self.usd,
        )

    async def _spend(self, cost_center, amount, on):
        """Post a balanced expense tagged to a cost center (→ cost entry of -amount)."""
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = await JournalEntry.create(
            date=on,
            journal=self.journal.id,
            currency=self.usd.id,
            state="Draft",
        )
        await JournalEntryLine.create(
            entry=entry,
            account=self.expense,
            debit=amount,
            credit=0.0,
            label="Spend",
            cost_center=cost_center,
        )
        await JournalEntryLine.create(
            entry=entry,
            account=self.bank,
            debit=0.0,
            credit=amount,
            label="Spend",
        )
        await entry.post()


class TestBudget(BudgetTestBase):
    async def test_practical_amount_and_achievement(self):
        Budget = get_model("Budget")
        BudgetLine = get_model("BudgetLine")
        cc = await self._cost_center()

        budget = await Budget.create(
            name="2026 Plan",
            date_from=date(2026, 1, 1),
            date_to=date(2026, 12, 31),
            company=self.company,
            currency=self.usd,
        )
        line = await BudgetLine.create(budget=budget, cost_center=cc, planned_amount=-1000.0)

        await self._spend(cc, 300.0, date(2026, 6, 1))  # cost entry -300 in-period

        await line.compute_practical()
        self.assertAlmostEqual(line.practical_amount, -300.0, places=2)
        self.assertAlmostEqual(line.achievement, 30.0, places=1)  # -300 / -1000 * 100

    async def test_out_of_period_excluded(self):
        Budget = get_model("Budget")
        BudgetLine = get_model("BudgetLine")
        cc = await self._cost_center()

        budget = await Budget.create(
            name="2026 Plan",
            date_from=date(2026, 1, 1),
            date_to=date(2026, 12, 31),
            company=self.company,
            currency=self.usd,
        )
        line = await BudgetLine.create(budget=budget, cost_center=cc, planned_amount=-1000.0)

        await self._spend(cc, 500.0, date(2025, 6, 1))  # before the period

        await line.compute_practical()
        self.assertAlmostEqual(line.practical_amount, 0.0, places=2)

    async def test_module_registered(self):
        Module = get_model("Module")
        self.assertIsNotNone(await Module.filter(identifier="accounting_budget").first())
