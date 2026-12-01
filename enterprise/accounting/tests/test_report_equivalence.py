# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Equivalence test: the seeded, data-defined Profit & Loss (report engine) must produce
the same subtotals as the legacy ProfitLossWizard for the same postings. This proves
the engine reproduces the standard report before it ever replaces the builder.
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestProfitLossEquivalence(TestCase):
    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")

        sfx = str(uuid.uuid4())[:6]
        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"Equiv Co {sfx}", currency=cls.usd.id)

        # One account per P&L type so every category is exercised.
        cls.bank = await Account.create(name="Bank", code=f"1000-{sfx}", type="Bank and Cash")
        cls.income = await Account.create(name="Sales", code=f"4000-{sfx}", type="Income")
        cls.other_income = await Account.create(name="Interest Income", code=f"4900-{sfx}", type="Other Income")
        cls.cogs = await Account.create(name="COGS", code=f"5000-{sfx}", type="Cost of Revenue")
        cls.opex = await Account.create(name="Rent", code=f"6000-{sfx}", type="Expense")
        cls.deprec = await Account.create(name="Depreciation", code=f"6500-{sfx}", type="Depreciation")
        cls.finance = await Account.create(name="Interest Expense", code=f"7000-{sfx}", type="Finance Cost")

        seq = await Sequence.create(identifier=f"equiv_misc_{sfx}", prefix="EQ-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.bank.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )

        async def post(lines):
            entry = await JournalEntry.create(
                date=date(2025, 6, 1), journal=cls.journal.id, state="Draft", company=cls.company.id
            )
            for ln in lines:
                ln["entry"] = entry.id
            await JournalEntryLine.create(lines)
            await entry.post()

        # Revenue 1000, Other income 50, COGS 400, Opex 200, Depreciation 100, Finance 30
        await post(
            [
                {"account": cls.bank.id, "debit": 1000, "credit": 0, "label": "x"},
                {"account": cls.income.id, "debit": 0, "credit": 1000, "label": "x"},
            ]
        )
        await post(
            [
                {"account": cls.bank.id, "debit": 50, "credit": 0, "label": "x"},
                {"account": cls.other_income.id, "debit": 0, "credit": 50, "label": "x"},
            ]
        )
        await post(
            [
                {"account": cls.cogs.id, "debit": 400, "credit": 0, "label": "x"},
                {"account": cls.bank.id, "debit": 0, "credit": 400, "label": "x"},
            ]
        )
        await post(
            [
                {"account": cls.opex.id, "debit": 200, "credit": 0, "label": "x"},
                {"account": cls.bank.id, "debit": 0, "credit": 200, "label": "x"},
            ]
        )
        await post(
            [
                {"account": cls.deprec.id, "debit": 100, "credit": 0, "label": "x"},
                {"account": cls.bank.id, "debit": 0, "credit": 100, "label": "x"},
            ]
        )
        await post(
            [
                {"account": cls.finance.id, "debit": 30, "credit": 0, "label": "x"},
                {"account": cls.bank.id, "debit": 0, "credit": 30, "label": "x"},
            ]
        )

    async def test_engine_matches_legacy_wizard(self):
        FinancialReport = get_model("FinancialReport")
        ProfitLossWizard = get_model("ProfitLossWizard")

        d_from, d_to = date(2025, 1, 1), date(2025, 12, 31)

        # Engine (seeded data-defined report)
        report = await FinancialReport.filter(code="profit_loss").first()
        self.assertIsNotNone(report, "seeded Profit & Loss report must exist")
        tree = await report.run(date_from=d_from, date_to=d_to, company_id=self.company.id)
        eng = {s["label"]: s["amount"] for s in tree["sections"]}

        # Legacy wizard
        wiz = await ProfitLossWizard.new({"date_from": d_from, "date_to": d_to, "company": self.company.id})
        data = await wiz._get_report_data()

        # Subtotals must match line-for-line
        self.assertAlmostEqual(eng["Revenue"], data["total_revenue"], places=2)
        self.assertAlmostEqual(eng["Cost of Sales"], data["total_cost_of_sales"], places=2)
        self.assertAlmostEqual(eng["Gross Profit"], data["gross_profit"], places=2)
        self.assertAlmostEqual(eng["Operating Expenses"], data["total_operating_expenses"], places=2)
        self.assertAlmostEqual(eng["Depreciation"], data["total_depreciation"], places=2)
        self.assertAlmostEqual(eng["Operating Profit"], data["operating_profit"], places=2)
        self.assertAlmostEqual(eng["Other Income"], data["total_other_income"], places=2)
        self.assertAlmostEqual(eng["Finance Costs"], data["total_finance_costs"], places=2)
        self.assertAlmostEqual(eng["Profit Before Tax"], data["profit_before_tax"], places=2)
        self.assertAlmostEqual(eng["Net Profit"], data["net_profit"], places=2)

        # Sanity on the arithmetic: 1000 - 400 = 600 gross; net = 600-200-100+50-30 = 320
        self.assertAlmostEqual(eng["Gross Profit"], 600.0, places=2)
        self.assertAlmostEqual(eng["Net Profit"], 320.0, places=2)


class TestBalanceSheetEquivalence(TestCase):
    """The seeded Balance Sheet must match the legacy BalanceSheetWizard — including
    the current-year-earnings (retained earnings) handling expressed as a type group."""

    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")

        sfx = str(uuid.uuid4())[:6]
        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"BS Co {sfx}", currency=cls.usd.id)

        cls.bank = await Account.create(name="Bank", code=f"1000-{sfx}", type="Bank and Cash")
        cls.fixed = await Account.create(name="Equipment", code=f"1500-{sfx}", type="Fixed Assets")
        cls.payable = await Account.create(name="Trade Payables", code=f"2000-{sfx}", type="Payable")
        cls.equity = await Account.create(name="Capital", code=f"3000-{sfx}", type="Equity")
        cls.income = await Account.create(name="Sales", code=f"4000-{sfx}", type="Income")
        cls.expense = await Account.create(name="Rent", code=f"6000-{sfx}", type="Expense")

        seq = await Sequence.create(identifier=f"bs_misc_{sfx}", prefix="BS-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.bank.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )

        async def post(lines):
            entry = await JournalEntry.create(
                date=date(2025, 6, 1), journal=cls.journal.id, state="Draft", company=cls.company.id
            )
            for ln in lines:
                ln["entry"] = entry.id
            await JournalEntryLine.create(lines)
            await entry.post()

        await post(
            [
                {"account": cls.bank.id, "debit": 1000, "credit": 0, "label": "sale"},
                {"account": cls.income.id, "debit": 0, "credit": 1000, "label": "sale"},
            ]
        )
        await post(
            [
                {"account": cls.expense.id, "debit": 600, "credit": 0, "label": "rent"},
                {"account": cls.bank.id, "debit": 0, "credit": 600, "label": "rent"},
            ]
        )
        await post(
            [
                {"account": cls.fixed.id, "debit": 500, "credit": 0, "label": "equip"},
                {"account": cls.payable.id, "debit": 0, "credit": 500, "label": "equip"},
            ]
        )
        await post(
            [
                {"account": cls.bank.id, "debit": 800, "credit": 0, "label": "capital"},
                {"account": cls.equity.id, "debit": 0, "credit": 800, "label": "capital"},
            ]
        )

    async def test_engine_matches_legacy_wizard(self):
        FinancialReport = get_model("FinancialReport")
        BalanceSheetWizard = get_model("BalanceSheetWizard")
        as_of = date(2025, 12, 31)

        report = await FinancialReport.filter(code="balance_sheet").first()
        self.assertIsNotNone(report, "seeded Balance Sheet must exist")
        tree = await report.run(as_of_date=as_of, company_id=self.company.id)
        eng = {s["label"]: s["amount"] for s in tree["sections"]}

        wiz = await BalanceSheetWizard.new({"as_of_date": as_of, "company": self.company.id})
        data = await wiz._get_report_data()

        self.assertAlmostEqual(eng["Assets"], data["total_assets"], places=2)
        self.assertAlmostEqual(eng["Liabilities"], data["total_liabilities"], places=2)
        self.assertAlmostEqual(eng["Equity"], data["total_equity"], places=2)
        self.assertAlmostEqual(eng["Total Liabilities & Equity"], data["total_liabilities_equity"], places=2)

        # Arithmetic: assets 1000-600+800+500=1700; liab 500; equity 800 + (1000-600)=1200; balances.
        self.assertAlmostEqual(eng["Assets"], 1700.0, places=2)
        self.assertAlmostEqual(eng["Total Liabilities & Equity"], 1700.0, places=2)
