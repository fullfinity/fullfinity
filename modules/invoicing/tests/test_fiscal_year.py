# SPDX-License-Identifier: Apache-2.0
"""A company's fiscal year is the one every report uses — never a 1 January of its own.

Before this, Fullfinity had no fiscal year at all. Every report default, the balance
sheet's "Previous Period" comparison, budgets and consolidation runs assumed the year
starts on 1 January. For a company whose year ends on 31 March (India, Japan) or 30 June
(Australia), reports opened on the wrong year and comparisons landed mid-year — nothing
raised. And the balance sheet showed every year's profit as one figure.

Pinned here:
- the date rule (`fiscal_year_bounds`) and the one place it is read (`Configuration.fiscal_year`);
- a localization's statutory year end is a starting point that never overwrites a choice;
- report wizards open on the fiscal year; the balance sheet's previous period is the close
  of the previous fiscal year, and its equity splits retained from current-year earnings;
- no code computes a year start on its own (the gate at the bottom).

Run: ./fullfinity-server -c config.yaml test --module invoicing -k test_fiscal_year
"""

import re
import uuid
from datetime import date, timedelta
from pathlib import Path

from fullfinity.engine.base import Q, as_company, get_model, readable_date
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.testing import TestCase
from fullfinity.modules.invoicing.models._fiscal import (
    fiscal_months, fiscal_quarter_bounds, fiscal_year_bounds, fiscal_year_label, report_periods,
)


class FiscalYearBoundsTest(TestCase):
    async def test_a_march_year_end(self):
        self.assertEqual(fiscal_year_bounds(date(2026, 2, 10), "March", 31), (date(2025, 4, 1), date(2026, 3, 31)))
        self.assertEqual(fiscal_year_bounds(date(2026, 3, 31), "March", 31), (date(2025, 4, 1), date(2026, 3, 31)))
        self.assertEqual(fiscal_year_bounds(date(2026, 4, 1), "March", 31), (date(2026, 4, 1), date(2027, 3, 31)))

    async def test_the_calendar_year(self):
        self.assertEqual(fiscal_year_bounds(date(2026, 7, 4), "December", 31), (date(2026, 1, 1), date(2026, 12, 31)))

    async def test_a_day_past_the_month_end_is_its_last_day(self):
        self.assertEqual(fiscal_year_bounds(date(2026, 8, 1), "June", 31), (date(2026, 7, 1), date(2027, 6, 30)))
        # 29 February in a common year ends on the 28th; in a leap year on the 29th.
        self.assertEqual(fiscal_year_bounds(date(2027, 1, 15), "February", 29), (date(2026, 3, 1), date(2027, 2, 28)))
        self.assertEqual(fiscal_year_bounds(date(2028, 1, 15), "February", 29), (date(2027, 3, 1), date(2028, 2, 29)))


class FiscalPeriodsTest(TestCase):
    """The one-click periods a report toolbar offers: months are calendar months,
    quarters and years are FISCAL."""

    async def test_fiscal_quarters_run_from_the_year_start(self):
        self.assertEqual(fiscal_quarter_bounds(date(2026, 5, 10), "March", 31), (date(2026, 4, 1), date(2026, 6, 30)))
        self.assertEqual(fiscal_quarter_bounds(date(2026, 2, 10), "March", 31), (date(2026, 1, 1), date(2026, 3, 31)))
        self.assertEqual(fiscal_quarter_bounds(date(2026, 8, 20), "December", 31), (date(2026, 7, 1), date(2026, 9, 30)))

    async def test_periods_for_a_march_year_end(self):
        periods = report_periods(date(2026, 5, 10), "March", 31)
        ranges = dict(periods["ranges"])
        self.assertEqual(ranges["This Month"], (date(2026, 5, 1), date(2026, 5, 31)))
        self.assertEqual(ranges["Last Month"], (date(2026, 4, 1), date(2026, 4, 30)))
        self.assertEqual(ranges["This Fiscal Quarter"], (date(2026, 4, 1), date(2026, 6, 30)))
        self.assertEqual(ranges["Last Fiscal Quarter"], (date(2026, 1, 1), date(2026, 3, 31)))
        self.assertEqual(ranges["Fiscal Year to Date"], (date(2026, 4, 1), date(2026, 5, 10)))
        self.assertEqual(ranges["Last Fiscal Year"], (date(2025, 4, 1), date(2026, 3, 31)))
        dates = dict(periods["dates"])
        self.assertEqual(dates["End of Last Fiscal Year"], date(2026, 3, 31))

    async def test_any_invoicing_user_can_ask_for_their_companys_periods(self):
        company = (await get_model("Company").create(name=f"FY Periods Co {uuid.uuid4().hex[:6]}"))[0]
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("fiscal_year_end_month", "June", company.id)
        await CompanyConfig.set_value("fiscal_year_end_day", 30, company.id)
        async with self.act_as_role("invoicing_user"):
            result = await get_model("Company").report_periods(company_id=company.id)
        expected = report_periods(date.today(), "June", 30)
        labels = [item["label"] for item in result["ranges"]]
        self.assertIn("This Fiscal Year", labels)
        this_year = next(item for item in result["ranges"] if item["label"] == "This Fiscal Year")
        start, end = dict(expected["ranges"])["This Fiscal Year"]
        self.assertEqual(this_year["value"], [start.isoformat(), end.isoformat()])


class FiscalMonthsTest(TestCase):
    async def test_months_run_from_the_year_start(self):
        months = fiscal_months(date(2025, 4, 1))
        self.assertEqual(months[0], (date(2025, 4, 1), date(2025, 4, 30)))
        self.assertEqual(months[-1], (date(2026, 3, 1), date(2026, 3, 31)))

    async def test_a_mid_month_year_end_has_whole_months(self):
        months = fiscal_months(date(2025, 6, 16))
        self.assertEqual(months[0], (date(2025, 6, 16), date(2025, 7, 15)))
        self.assertEqual(months[-1], (date(2026, 5, 16), date(2026, 6, 15)))

    async def test_labels(self):
        self.assertEqual(fiscal_year_label(date(2026, 1, 1), date(2026, 12, 31)), "2026")
        self.assertEqual(fiscal_year_label(date(2025, 4, 1), date(2026, 3, 31)), "2025–26")

    async def test_the_overview_compares_fiscal_years(self):
        # The revenue chart is the books' year: it opens on the fiscal year's first month,
        # and its two lines are this fiscal year and the last.
        company = (await get_model("Company").create(name=f"FY Chart Co {uuid.uuid4().hex[:6]}"))[0]
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("fiscal_year_end_month", "March", company.id)
        await CompanyConfig.set_value("fiscal_year_end_day", 31, company.id)
        await company.fetch_related("currency")
        start, end = fiscal_year_bounds(date.today(), "March", 31)
        last_start, last_end = fiscal_year_bounds(start - timedelta(days=1), "March", 31)
        with as_company(company.id):
            data = await get_model("InvoicingOverview")._compute_revenue_trends(
                Q(company__id__in={company.id}), company.currency
            )
        self.assertEqual(len(data), 12)
        self.assertEqual(data[0]["month"], format_localized(date(2026, 4, 1), "%b"))
        self.assertIn(fiscal_year_label(last_start, last_end), data[0])
        self.assertIn(fiscal_year_label(start, end), data[0])  # April is always past


class FiscalYearSettingTest(TestCase):
    async def _company(self, name, month=None, day=None):
        company = (await get_model("Company").create(name=f"{name} {uuid.uuid4().hex[:6]}"))[0]
        if month:
            CompanyConfig = get_model("CompanyConfig")
            await CompanyConfig.set_value("fiscal_year_end_month", month, company.id)
            await CompanyConfig.set_value("fiscal_year_end_day", day, company.id)
        return company

    async def test_each_company_reads_its_own_year_end(self):
        Configuration = get_model("Configuration")
        march = await self._company("FY March Co", "March", 31)
        calendar_co = await self._company("FY Calendar Co")
        self.assertEqual(
            await Configuration.fiscal_year(date(2026, 2, 10), march.id), (date(2025, 4, 1), date(2026, 3, 31))
        )
        self.assertEqual(
            await Configuration.fiscal_year(date(2026, 2, 10), calendar_co.id), (date(2026, 1, 1), date(2026, 12, 31))
        )

    async def test_the_company_acted_for_is_the_default(self):
        march = await self._company("FY Acting Co", "March", 31)
        with as_company(march.id):
            start, _end = await get_model("Configuration").fiscal_year(date(2026, 2, 10))
        self.assertEqual(start, date(2025, 4, 1))

    async def test_a_localization_suggests_its_year_end_once(self):
        module = await get_model("Module").filter(identifier="l10n_in").first()
        self.assertIsNotNone(module, "the India localization module record must exist")
        CompanyConfig = get_model("CompanyConfig")
        Configuration = get_model("Configuration")

        # The defaults step alone: the whole adoption also applies the pack's taxes and rules,
        # which exist only where the pack is installed — not in an invoicing-only run.
        fresh = await self._company("FY IN Co")
        await Configuration._apply_localization_defaults(module, fresh.id)
        self.assertEqual(await CompanyConfig.get_value("fiscal_year_end_month", fresh.id), "March")
        self.assertEqual(int(await CompanyConfig.get_value("fiscal_year_end_day", fresh.id)), 31)

        chosen = await self._company("FY IN Chosen Co", "September", 30)
        await Configuration._apply_localization_defaults(module, chosen.id)
        self.assertEqual(
            await CompanyConfig.get_value("fiscal_year_end_month", chosen.id), "September",
            "adopting a localization must never move a year end the company chose",
        )

    async def test_report_wizards_open_on_the_fiscal_year(self):
        march = await self._company("FY Wizard Co", "March", 31)
        with as_company(march.id):
            expected, _end = await get_model("Configuration").fiscal_year(date.today())
            for name in ("ProfitLossWizard", "GeneralLedgerWizard", "CashFlowStatementWizard", "TaxReturnWizard"):
                wizard = await get_model(name).new({})
                self.assertEqual(wizard.date_from, expected, f"{name} must open on the fiscal year start")


class FiscalBalanceSheetTest(TestCase):
    """A company whose fiscal year ends on 31 March: 1000 of profit in FY 2024-25 and 300
    in FY 2025-26, read as of 31 December 2025."""

    @classmethod
    async def setUpClass(cls):
        sfx = uuid.uuid4().hex[:6]
        Account = get_model("Account")
        cls.usd = await get_model("Currency").filter(name="USD").first()
        cls.company = (await get_model("Company").create(name=f"FY BS Co {sfx}", currency=cls.usd.id))[0]
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("fiscal_year_end_month", "March", cls.company.id)
        await CompanyConfig.set_value("fiscal_year_end_day", 31, cls.company.id)

        cls.bank = (await Account.create(name="Bank", code=f"1000-{sfx}", type="Bank and Cash"))[0]
        cls.equity = (await Account.create(name="Capital", code=f"3000-{sfx}", type="Equity"))[0]
        cls.income = (await Account.create(name="Sales", code=f"4000-{sfx}", type="Income"))[0]
        seq = (await get_model("Sequence").create(identifier=f"fy_bs_{sfx}", prefix="FY-", size=4, next_number=1))[0]
        cls.journal = (
            await get_model("Journal").create(
                name=f"FY Misc {sfx}", type="Miscellaneous", default_account=cls.bank.id,
                company=cls.company.id, currency=cls.usd.id, numbering_sequence=seq.id,
            )
        )[0]

        async def post(day, account, amount):
            entry = (
                await get_model("JournalEntry").create(
                    date=day, journal=cls.journal.id, state="Draft", company=cls.company.id
                )
            )[0]
            await get_model("JournalEntryLine").create([
                {"entry": entry.id, "account": cls.bank.id, "debit": amount, "credit": 0, "label": "in"},
                {"entry": entry.id, "account": account.id, "debit": 0, "credit": amount, "label": "in"},
            ])
            await entry.post()

        await post(date(2025, 1, 15), cls.equity, 500)   # capital
        await post(date(2025, 2, 1), cls.income, 1000)   # FY 2024-25
        await post(date(2025, 6, 1), cls.income, 300)    # FY 2025-26

    async def _wizard(self, **vals):
        return await get_model("BalanceSheetWizard").new(
            {"as_of_date": date(2025, 12, 31), "company": self.company.id, **vals}
        )

    async def test_equity_splits_at_the_fiscal_year_start(self):
        data = await (await self._wizard())._get_report_data()
        self.assertAlmostEqual(data["retained_earnings"], 1000.0, places=2)
        self.assertAlmostEqual(data["current_year_earnings"], 300.0, places=2)
        self.assertAlmostEqual(data["total_equity"], 1800.0, places=2)
        self.assertTrue(data["is_balanced"])

    async def test_previous_period_is_the_close_of_the_previous_fiscal_year(self):
        result = await (await self._wizard(comparison="Previous Period")).action_generate_report()
        data = result["report_data"]
        self.assertEqual(data["comparison_label"], readable_date(date(2025, 3, 31)))
        # At that close the whole 1000 was the then-current year's earnings.
        self.assertAlmostEqual(data["prev_current_year_earnings"], 1000.0, places=2)
        self.assertAlmostEqual(data["prev_retained_earnings"], 0.0, places=2)


# The gate. A year start computed in place is how the 1 January assumption shipped in eleven
# places; it fails here instead. A rule that is GENUINELY calendar-year (not the books' year)
# goes in the allowlist with its reason.
_ROOT = Path(__file__).resolve().parents[3]  # .../fullfinity (the package)
_YEAR_START = re.compile(
    r"replace\(\s*month\s*=\s*1\s*,\s*day\s*=\s*1\s*\)"
    r"|replace\(\s*month\s*=\s*12\s*,\s*day\s*=\s*31\s*\)"
    r"|\bdate\([^()]*,\s*1\s*,\s*1\s*\)"
    r"|\bdate\([^()]*,\s*12\s*,\s*31\s*\)"
)
_ALLOWED = {
    # Relative-date tokens in filter expressions ("start of this year") are calendar
    # words by definition; a fiscal token would be a separate, named one.
    "engine/Q.py",
    # The One-Stop Shop threshold (€10,000) is measured per CALENDAR year by law (Article
    # 59c of the VAT Directive), whatever the company's fiscal year.
    "modules/l10n_eu_oss/models/oss_return.py",
    # Singapore's CPF works in CALENDAR years by statute: rate tables and the Ordinary Wage
    # ceiling change on 1 January, and the Additional Wage ceiling is per calendar year.
    "modules/l10n_sg_payroll/models/_cpf.py",
    "modules/l10n_sg_payroll/models/payroll_sg.py",
}


class NoYearStartOfItsOwnTest(TestCase):
    async def test_no_code_computes_a_year_start_on_its_own(self):
        offenders = []
        for path in _ROOT.rglob("*.py"):
            rel = path.relative_to(_ROOT).as_posix()
            if "/tests/" in rel or "/demo/" in rel or rel.endswith("_demo.py") or rel in _ALLOWED:
                continue
            if "node_modules" in rel or "/static/" in rel:
                continue
            for lineno, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
                if _YEAR_START.search(line) and not line.lstrip().startswith("#"):
                    offenders.append(f"{rel}:{lineno}: {line.strip()}")
        self.assertEqual(
            offenders, [],
            "A year start computed in place assumes 1 January. Ask the company's fiscal year "
            "instead — `await get_model('Configuration').fiscal_year(on, company_id)` — or, for a "
            "rule that is genuinely calendar-year, add the file to _ALLOWED with the reason.",
        )
