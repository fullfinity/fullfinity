# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `rate_open_foreign_expenses` data migration.

Expenses carried no exchange rate and posting booked a foreign receipt at par. A draft
re-reads its rate on edit or submit, but a report already Submitted or Approved is frozen —
nothing looks its rate up before it posts — so the hook rates those lines once, from the
CurrencyRate history on each line's own date.

Run: ./fullfinity-server -c config.yaml test --module hr_expense -k rate_migration
"""
import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.hr_expense.migrations import rate_open_foreign_expenses


class TestExpenseRateMigration(TestCase):
    async def _setup(self):
        sfx = uuid.uuid4().hex[:5]
        usd = await get_model("Currency").filter(name="USD").first()
        self.eur = await get_model("Currency").filter(name="EUR").include_archived().first()
        self.company = await get_model("Company").create(name=f"Rate Co {sfx}", currency=usd.id)
        await get_model("CurrencyRate").create(
            currency=self.eur.id, company=self.company.id, date=date(2024, 3, 1), rate=1.25
        )
        account = await get_model("Account").create(name="Travel", code=f"6-{sfx}", type="Expense")
        self.category = await get_model("ExpenseCategory").create(name=f"Travel {sfx}", account=account.id)
        self.employee = await get_model("Employee").create(name=f"Emp {sfx}", company=self.company.id)

    async def _line_on(self, state):
        report = await get_model("ExpenseReport").create(
            name="Trip", employee=self.employee.id, company=self.company.id, date=date(2024, 3, 9)
        )
        line = await get_model("Expense").create(
            report=report.id, company=self.company.id, description="Hotel",
            category=self.category.id, amount=100.0, currency=self.eur.id, date=date(2024, 3, 5),
        )
        # Wind the line back to what an existing database carries — no rate — and freeze the
        # report in the given state, as it was before the rate existed.
        await get_model("Expense").update([line], exchange_rate=1.0)
        await get_model("ExpenseReport").update([report], state=state)
        return line

    async def test_rates_a_frozen_report_awaiting_posting(self):
        await self._setup()
        line = await self._line_on("Approved")
        await rate_open_foreign_expenses(self.env)
        fresh = await get_model("Expense").filter(id=line.id).first()
        self.assertAlmostEqual(fresh.exchange_rate, 1.25)
        self.assertEqual(fresh.total_company_currency, 125.0)

    async def test_leaves_posted_history_alone(self):
        await self._setup()
        line = await self._line_on("Posted")
        await rate_open_foreign_expenses(self.env)
        fresh = await get_model("Expense").filter(id=line.id).first()
        self.assertAlmostEqual(fresh.exchange_rate, 1.0, msg="a posted line's rate is history")
