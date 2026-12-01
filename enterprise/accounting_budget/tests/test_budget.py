# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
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
        seq = await Sequence.create(identifier=f"bud_misc_{sfx}", prefix="MISC-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.bank.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )

    async def _tag(self):
        dim = await get_model("Dimension").create(name="Departments", company=self.company.id)
        return await get_model("DimensionValue").create(
            name="Marketing",
            code=f"T-{uuid.uuid4().hex[:5]}",
            dimension=dim.id,
            company=self.company,
            currency=self.usd,
        )

    async def _spend(self, tag, amount, on):
        """Post a balanced expense split 100% to a dimension value (→ -amount in-period)."""
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        Distribution = get_model("DimensionSplit")
        entry = await JournalEntry.create(
            date=on,
            journal=self.journal.id,
            currency=self.usd.id,
            state="Draft",
        )
        jel = await JournalEntryLine.create(
            entry=entry, account=self.expense, debit=amount, credit=0.0, label="Spend"
        )
        await Distribution.create(journal_entry_line=jel.id, dimension_value=tag.id, percent=100.0)
        await JournalEntryLine.create(
            entry=entry, account=self.bank, debit=0.0, credit=amount, label="Spend"
        )
        await entry.post()


class TestBudget(BudgetTestBase):
    async def test_practical_amount_and_achievement(self):
        Budget = get_model("Budget")
        BudgetLine = get_model("BudgetLine")
        tag = await self._tag()

        budget = await Budget.create(
            name="2026 Plan",
            date_from=date(2026, 1, 1),
            date_to=date(2026, 12, 31),
            company=self.company,
            currency=self.usd,
        )
        line = await BudgetLine.create(budget=budget, dimension_value=tag, planned_amount=1000.0)

        await self._spend(tag, 300.0, date(2026, 6, 1))  # 300 spent in-period

        await line.compute_practical()
        # A cost line compares spend with planned spend, both positive. The balance is income
        # less costs (-300); compared with a positive plan it read as -30%.
        self.assertEqual(line.kind, "Cost")
        self.assertAlmostEqual(line.practical_amount, 300.0, places=2)
        self.assertAlmostEqual(line.achievement, 30.0, places=1)

    async def test_out_of_period_excluded(self):
        Budget = get_model("Budget")
        BudgetLine = get_model("BudgetLine")
        tag = await self._tag()

        budget = await Budget.create(
            name="2026 Plan",
            date_from=date(2026, 1, 1),
            date_to=date(2026, 12, 31),
            company=self.company,
            currency=self.usd,
        )
        line = await BudgetLine.create(budget=budget, dimension_value=tag, planned_amount=1000.0)

        await self._spend(tag, 500.0, date(2025, 6, 1))  # before the period

        await line.compute_practical()
        self.assertAlmostEqual(line.practical_amount, 0.0, places=2)

    async def test_foreign_bill_actual_is_in_the_company_currency(self):
        """A 100 EUR bill at 2.0 costs 200 in the books; the budget's actual must say 200 too,
        not add the bill's 100 EUR face amount to company-currency journal amounts."""
        Account = get_model("Account")
        Currency = get_model("Currency")
        FinancialDocument = get_model("FinancialDocument")
        sfx = uuid.uuid4().hex[:6]
        eur = await Currency.filter(name="EUR").include_archived().first()
        if eur is None:
            eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)
        else:
            await eur.update(active=True)
        await get_model("CurrencyRate").create(
            currency=eur.id, company=self.company.id, date=date(2026, 1, 1), rate=2.0
        )
        payable = await Account.create(name="Payable", code=f"2-{sfx}", type="Payable", reconcile=True)
        purchase_journal = await get_model("Journal").create(
            name=f"Purchases {sfx}", type="Purchase", default_account=payable.id,
            company=self.company.id, currency=self.usd.id,
            numbering_sequence=(await get_model("Sequence").create(
                identifier=f"bud_bill_{sfx}", prefix=f"BILL-{sfx}-", size=4, next_number=1
            )).id,
        )
        vendor = await get_model("Contact").create(name=f"Vendor {sfx}", is_vendor=True, entity_type="Company")
        tag = await self._tag()

        bill = (await FinancialDocument.create(
            type="Vendor Bill", contact=vendor.id, journal=purchase_journal.id,
            company=self.company.id, currency=eur.id, date=date(2026, 3, 1),
        ))[0]
        await bill.update(lines=[["create", {
            "description": "Ads", "quantity": 1.0, "unit_price": 100.0, "account": self.expense.id,
        }]])
        await bill.fetch_related("lines")
        await get_model("DimensionSplit").create(
            document_line=bill.lines[0].id, dimension_value=tag.id, percent=100.0
        )
        await bill.post()

        gl = await get_model("JournalEntryLine").filter(
            account=self.expense.id, entry__state="Posted"
        ).all()
        self.assertEqual(round(sum(l.credit - l.debit for l in gl), 2), -200.0)

        budget = await get_model("Budget").create(
            name="2026 Plan", date_from=date(2026, 1, 1), date_to=date(2026, 12, 31),
            company=self.company, currency=self.usd,
        )
        line = await get_model("BudgetLine").create(budget=budget, dimension_value=tag, planned_amount=1000.0)
        await line.compute_practical()
        self.assertAlmostEqual(line.practical_amount, 200.0, places=2)

        distribution = await get_model("DimensionSplit").filter(dimension_value=tag.id).first()
        self.assertAlmostEqual(distribution.amount, -200.0, places=2)

    async def test_an_income_line_compares_earnings(self):
        tag = await self._tag()
        budget = await get_model("Budget").create(
            name="2026 Sales", date_from=date(2026, 1, 1), date_to=date(2026, 12, 31),
            company=self.company, currency=self.usd,
        )
        line = await get_model("BudgetLine").create(
            budget=budget, dimension_value=tag, kind="Income", planned_amount=1000.0
        )
        await self._spend(tag, 300.0, date(2026, 6, 1))  # a cost against an income line
        await line.compute_practical()
        self.assertAlmostEqual(line.practical_amount, -300.0, places=2)
        self.assertAlmostEqual(line.achievement, -30.0, places=1)

    async def _earn(self, tag, amount, on):
        """Post a balanced receipt credited to a line split to a dimension value (→ +amount in-period)."""
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        entry = await JournalEntry.create(date=on, journal=self.journal.id, currency=self.usd.id, state="Draft")
        await JournalEntryLine.create(entry=entry, account=self.bank, debit=amount, credit=0.0, label="Earn")
        jel = await JournalEntryLine.create(entry=entry, account=self.expense, debit=0.0, credit=amount, label="Earn")
        await get_model("DimensionSplit").create(journal_entry_line=jel.id, dimension_value=tag.id, percent=100.0)
        await entry.post()

    async def test_ledger_data_2_decides_each_lines_direction_from_its_actuals(self):
        """A planned amount's sign cannot say what it budgets — people type costs as positive
        figures (the demo did). Negative plans were costs; a positive plan is a cost when its
        tag spends, income when it earns, and a cost when nothing has posted yet."""
        from fullfinity.enterprise.accounting_budget.migrations import budget_lines_say_their_direction
        from fullfinity.engine.context import env_ctx

        BudgetLine = get_model("BudgetLine")
        budget = await get_model("Budget").create(
            name="Legacy", date_from=date(2026, 1, 1), date_to=date(2026, 12, 31),
            company=self.company, currency=self.usd,
        )
        spending, earning, idle, old_style = (await self._tag(), await self._tag(),
                                              await self._tag(), await self._tag())
        await self._spend(spending, 400.0, date(2026, 3, 1))
        await self._earn(earning, 900.0, date(2026, 3, 1))
        rows = {
            "old_style": await BudgetLine.create(budget=budget, dimension_value=old_style, planned_amount=-1000.0),
            "spending": await BudgetLine.create(budget=budget, dimension_value=spending, planned_amount=1500.0),
            "earning": await BudgetLine.create(budget=budget, dimension_value=earning, planned_amount=2000.0),
            "idle": await BudgetLine.create(budget=budget, dimension_value=idle, planned_amount=500.0),
        }

        await budget_lines_say_their_direction(env_ctx.get())

        got = {
            name: await BudgetLine.filter(id=line.id).get() for name, line in rows.items()
        }
        self.assertEqual((got["old_style"].kind, got["old_style"].planned_amount), ("Cost", 1000.0))
        self.assertEqual((got["spending"].kind, got["spending"].planned_amount), ("Cost", 1500.0))
        self.assertEqual((got["earning"].kind, got["earning"].planned_amount), ("Income", 2000.0))
        self.assertEqual((got["idle"].kind, got["idle"].planned_amount), ("Cost", 500.0))

    async def test_module_registered(self):
        Module = get_model("Module")
        self.assertIsNotNone(await Module.filter(identifier="accounting_budget").first())
