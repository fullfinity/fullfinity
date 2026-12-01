# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The configurable Balance Sheet follows the company's FISCAL year.

Its equity line "Retained Earnings (Current Year)" summed every year's profit — right in
total, wrong in name, and without the split a balance sheet shows. A report line now names
the part of the fiscal timeline it sums (`FinancialReportLine.period`), and the shipped
Balance Sheet shows "Retained Earnings" (earlier fiscal years) and "Current Year Earnings".

Also the fixture for accounting ledger entry 1 (`split_balance_sheet_earnings`), which moves
an existing database from the one line to the two without ever counting a year twice.

Run: ./fullfinity-server -c config.yaml test --module accounting -k test_fiscal_year_reports
"""

import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.enterprise.accounting.migrations import split_balance_sheet_earnings


def _flatten(nodes):
    for node in nodes:
        yield node
        yield from _flatten(node.get("children") or [])


class FiscalBalanceSheetEngineTest(TestCase):
    """Fiscal year ends 31 March: 1000 of profit in FY 2024-25, 300 in FY 2025-26."""

    @classmethod
    async def setUpClass(cls):
        sfx = uuid.uuid4().hex[:6]
        Account = get_model("Account")
        usd = await get_model("Currency").filter(name="USD").first()
        cls.company = (await get_model("Company").create(name=f"FY Engine Co {sfx}", currency=usd.id))[0]
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("fiscal_year_end_month", "March", cls.company.id)
        await CompanyConfig.set_value("fiscal_year_end_day", 31, cls.company.id)

        bank = (await Account.create(name="Bank", code=f"1000-{sfx}", type="Bank and Cash"))[0]
        equity = (await Account.create(name="Capital", code=f"3000-{sfx}", type="Equity"))[0]
        income = (await Account.create(name="Sales", code=f"4000-{sfx}", type="Income"))[0]
        seq = (await get_model("Sequence").create(identifier=f"fy_eng_{sfx}", prefix="FE-", size=4, next_number=1))[0]
        journal = (
            await get_model("Journal").create(
                name=f"FY Eng {sfx}", type="Miscellaneous", default_account=bank.id,
                company=cls.company.id, currency=usd.id, numbering_sequence=seq.id,
            )
        )[0]

        async def post(day, account, amount):
            entry = (
                await get_model("JournalEntry").create(date=day, journal=journal.id, state="Draft", company=cls.company.id)
            )[0]
            await get_model("JournalEntryLine").create([
                {"entry": entry.id, "account": bank.id, "debit": amount, "credit": 0, "label": "in"},
                {"entry": entry.id, "account": account.id, "debit": 0, "credit": amount, "label": "in"},
            ])
            await entry.post()

        await post(date(2025, 1, 15), equity, 500)
        await post(date(2025, 2, 1), income, 1000)
        await post(date(2025, 6, 1), income, 300)

    async def _run(self, **kwargs):
        report = await get_model("FinancialReport").filter(code="balance_sheet").first()
        self.assertIsNotNone(report, "seeded Balance Sheet must exist")
        return await report.run(as_of_date=date(2025, 12, 31), company_id=self.company.id, **kwargs)

    def _amounts(self, tree):
        return {n["label"]: n.get("amount") for n in _flatten(tree["sections"])}

    async def test_equity_splits_at_the_fiscal_year_start(self):
        tree = await self._run()
        amounts = self._amounts(tree)
        sections = {s["label"]: s.get("amount") for s in tree["sections"]}
        self.assertAlmostEqual(amounts["Retained Earnings"], 1000.0, places=2)
        self.assertAlmostEqual(amounts["Current Year Earnings"], 300.0, places=2)
        self.assertAlmostEqual(sections["Equity"], 1800.0, places=2)
        self.assertAlmostEqual(sections["Total Liabilities & Equity"], sections["Assets"], places=2)

    async def test_the_engine_agrees_with_the_free_balance_sheet(self):
        amounts = self._amounts(await self._run())
        wizard = await get_model("BalanceSheetWizard").new({"as_of_date": date(2025, 12, 31), "company": self.company.id})
        data = await wizard._get_report_data()
        self.assertAlmostEqual(amounts["Retained Earnings"], data["retained_earnings"], places=2)
        self.assertAlmostEqual(amounts["Current Year Earnings"], data["current_year_earnings"], places=2)

    async def test_previous_period_compares_with_the_previous_fiscal_close(self):
        from fullfinity.enterprise.accounting.models.financial_report import _compute_comparison_dates

        self.assertEqual(
            _compute_comparison_dates(
                "Balance Sheet", "Previous Period", fiscal_start=date(2025, 4, 1), as_of_date=date(2025, 12, 31)
            ),
            {"as_of_date": date(2025, 3, 31)},
        )


class SplitEarningsMigrationTest(TestCase):
    """Ledger entry 1, from the state a database had before the split."""

    async def _old_state(self):
        Line = get_model("FinancialReportLine")
        retained = await Line.filter(identifier="bs_line_retained_earnings").first()
        self.assertIsNotNone(retained)
        await retained.update(label="Retained Earnings (Current Year)", period="Report Period")
        current = await Line.filter(identifier="bs_line_current_year_earnings").first()
        if current:
            # A shipped line is a system record the ORM refuses to delete; the state BEFORE
            # the migration simply did not have it, so it is removed below the ORM.
            await Line.flush("FinancialReportLine")
            await type(self).env.conn.execute('DELETE FROM "financialreportline" WHERE id = $1', current.id)
        return retained

    async def test_the_one_line_becomes_two(self):
        retained = await self._old_state()
        await split_balance_sheet_earnings(type(self).env)
        Line = get_model("FinancialReportLine")
        retained = await Line.filter(id=retained.id).first()
        current = await Line.filter(identifier="bs_line_current_year_earnings").first()
        self.assertEqual((retained.label, retained.period), ("Retained Earnings", "Earlier Fiscal Years"))
        self.assertIsNotNone(current)
        self.assertEqual(current.period, "Current Fiscal Year")
        self.assertEqual(current.parent_id, retained.parent_id)

    async def test_a_customer_label_is_kept_but_the_line_still_narrows(self):
        retained = await self._old_state()
        await retained.update(label="Accumulated Profits")
        await split_balance_sheet_earnings(type(self).env)
        retained = await get_model("FinancialReportLine").filter(id=retained.id).first()
        self.assertEqual(retained.label, "Accumulated Profits")
        self.assertEqual(retained.period, "Earlier Fiscal Years", "an all-years line beside the new one counts a year twice")

    async def test_running_twice_changes_nothing(self):
        await self._old_state()
        env = type(self).env
        await split_balance_sheet_earnings(env)
        Line = get_model("FinancialReportLine")
        before = [(r.identifier, r.label, r.period) for r in await Line.filter(report__code="balance_sheet").order_by("id ASC").all()]
        await split_balance_sheet_earnings(env)
        after = [(r.identifier, r.label, r.period) for r in await Line.filter(report__code="balance_sheet").order_by("id ASC").all()]
        self.assertEqual(before, after)
