# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Tests for the Australian statutory report definitions (AASB 101 Statement of
Profit or Loss and Statement of Financial Position / Balance Sheet).

Validates that the DRAFT seed installs as a well-formed, runnable report — not that
the layout is statutorily signed off (that needs accountant review, see the data file).
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestAuStatutoryReports(TestCase):
    async def test_au_profit_loss_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="au_profit_loss").first()
        self.assertIsNotNone(rep, "AU statutory P&L should be seeded")
        self.assertTrue(rep.is_system, "AU statutory P&L is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Profit & Loss")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # AASB 101 function-of-expense backbone
        for expected in (
            "revenue",
            "cost_of_sales",
            "gross_profit",
            "profit_before_income_tax",
            "income_tax_expense",
            "profit_for_year",
        ):
            self.assertIn(expected, codes, f"AU P&L should define line '{expected}'")

    async def test_au_profit_loss_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="au_profit_loss").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"], f"AU P&L formula for '{line.code}' should validate: {line.formula}"
                )

    async def test_au_profit_loss_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="au_profit_loss").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(date_from=date(2024, 1, 1), date_to=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "AU P&L should produce a report tree")

    # ------------------------------------------------------------------
    # Statement of Financial Position (Balance Sheet) — AASB 101
    # ------------------------------------------------------------------
    async def test_au_balance_sheet_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="au_balance_sheet").first()
        self.assertIsNotNone(rep, "AU statutory Balance Sheet should be seeded")
        self.assertTrue(rep.is_system, "AU statutory Balance Sheet is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Balance Sheet")
        self.assertEqual(rep.date_mode, "As of Date")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # AASB 101 Statement of Financial Position backbone
        for expected in (
            "current_assets",
            "non_current_assets",
            "total_assets",
            "current_liabilities",
            "non_current_liabilities",
            "total_liabilities",
            "net_assets",
            "total_equity",
        ):
            self.assertIn(expected, codes, f"AU Balance Sheet should define line '{expected}'")

    async def test_au_balance_sheet_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="au_balance_sheet").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"],
                    f"AU Balance Sheet formula for '{line.code}' should validate: {line.formula}",
                )

    async def test_au_balance_sheet_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="au_balance_sheet").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(as_of_date=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "AU Balance Sheet should produce a report tree")

    async def test_au_report_has_no_auto_menu(self):
        """Statutory reports are surfaced via the curated P&L menu, not their own —
        so the AU report must be show_in_menu=false with no auto-generated menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="au_profit_loss").first()
        self.assertFalse(rep.show_in_menu, "AU statutory report must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "AU statutory report must not auto-generate a menu")

    async def test_curated_menu_resolves_to_au_for_au_company(self):
        """The single curated Profit & Loss menu (report_type=profit_loss) must resolve to
        the Australian statutory report for a company whose fiscal_localization is l10n_au,
        and to the generic report otherwise — keyed on fiscal_localization, not country."""

        def _labels(tree):
            out = []
            stack = list(tree.get("sections") or [])
            while stack:
                node = stack.pop()
                if node.get("label"):
                    out.append(node["label"])
                stack.extend(node.get("children") or [])
            return out

        Company = get_model("Company")
        Currency = get_model("Currency")
        Module = get_model("Module")
        CompanyConfig = get_model("CompanyConfig")
        FinancialReportData = get_model("FinancialReportData")

        usd = await Currency.filter(name="USD").first()
        au_module = await Module.filter(identifier="l10n_au").first()

        # Company filing under l10n_au → curated P&L resolves to the AU statutory report.
        au_co = await Company.create(name="AU Co Resolve", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", au_module.id, au_co.id)
        au_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": au_co.id}
        )
        au_labels = _labels(await au_data.action_get_data())
        self.assertIn("Profit before income tax", au_labels, "AU company should get the AASB 101 P&L")

        # Company filing under a localization with NO statutory P&L → generic standard P&L
        # (no "Profit before income tax" line). Use the invoicing module as a stand-in
        # localization so the result is deterministic regardless of any global
        # fiscal_localization default.
        invoicing_module = await Module.filter(identifier="invoicing").first()
        plain_co = await Company.create(name="Plain Co Resolve", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", invoicing_module.id, plain_co.id)
        plain_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": plain_co.id}
        )
        plain_labels = _labels(await plain_data.action_get_data())
        self.assertNotIn("Profit before income tax", plain_labels, "non-AU localization should get the generic P&L")
        self.assertIn("Profit Before Tax", plain_labels, "generic P&L uses 'Profit Before Tax', not 'Profit before income tax'")
