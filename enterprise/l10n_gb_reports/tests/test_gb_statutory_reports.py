# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Tests for the UK statutory report definitions (Companies Act Format 1 P&L).

Validates that the DRAFT seed installs as a well-formed, runnable report — not that
the layout is statutorily signed off (that needs accountant review, see the data file).
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestGbStatutoryReports(TestCase):
    async def test_gb_profit_loss_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="gb_profit_loss").first()
        self.assertIsNotNone(rep, "GB statutory P&L should be seeded")
        self.assertTrue(rep.is_system, "GB statutory P&L is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Profit & Loss")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # Companies Act Format 1 backbone
        for expected in (
            "turnover",
            "cost_of_sales",
            "gross_profit",
            "operating_profit",
            "profit_before_taxation",
            "profit_for_year",
        ):
            self.assertIn(expected, codes, f"GB P&L should define line '{expected}'")

    async def test_gb_profit_loss_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="gb_profit_loss").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"], f"GB P&L formula for '{line.code}' should validate: {line.formula}"
                )

    async def test_gb_profit_loss_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="gb_profit_loss").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(date_from=date(2024, 1, 1), date_to=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "GB P&L should produce a report tree")

    async def test_gb_report_has_no_auto_menu(self):
        """Statutory reports are surfaced via the curated P&L menu, not their own —
        so the GB report must be show_in_menu=false with no auto-generated menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="gb_profit_loss").first()
        self.assertFalse(rep.show_in_menu, "GB statutory report must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "GB statutory report must not auto-generate a menu")

    async def test_curated_menu_resolves_to_gb_for_gb_company(self):
        """The single curated Profit & Loss menu (report_type=profit_loss) must resolve to
        the UK statutory report for a company whose fiscal_localization is l10n_gb, and to
        the generic report otherwise — keyed on fiscal_localization, not country."""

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
        gb_module = await Module.filter(identifier="l10n_gb").first()

        # Company filing under l10n_gb → curated P&L resolves to the GB statutory report.
        gb_co = await Company.create(name="GB Co Resolve", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", gb_module.id, gb_co.id)
        gb_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": gb_co.id}
        )
        gb_labels = _labels(await gb_data.action_get_data())
        self.assertIn("Turnover", gb_labels, "GB company should get the Companies Act P&L")

        # Company filing under a localization with NO statutory P&L → generic standard P&L
        # (no "Turnover" line). Use the invoicing module as a stand-in localization so the
        # result is deterministic regardless of any global fiscal_localization default.
        invoicing_module = await Module.filter(identifier="invoicing").first()
        plain_co = await Company.create(name="Plain Co Resolve", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", invoicing_module.id, plain_co.id)
        plain_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": plain_co.id}
        )
        plain_labels = _labels(await plain_data.action_get_data())
        self.assertNotIn("Turnover", plain_labels, "non-GB localization should get the generic P&L")
        self.assertIn("Revenue", plain_labels, "generic P&L uses 'Revenue', not 'Turnover'")

    # --- Balance Sheet (Companies Act Format 1) ----------------------------------

    async def test_gb_balance_sheet_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="gb_balance_sheet").first()
        self.assertIsNotNone(rep, "GB statutory Balance Sheet should be seeded")
        self.assertTrue(rep.is_system, "GB statutory Balance Sheet is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Balance Sheet")
        self.assertEqual(rep.date_mode, "As of Date", "Balance Sheet is an as-of snapshot")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # Companies Act Format 1 backbone (statutory subtotals + capital and reserves)
        for expected in (
            "fixed_assets",
            "current_assets",
            "creditors_within_one_year",
            "net_current_assets",
            "total_assets_less_current_liabilities",
            "creditors_after_one_year",
            "net_assets",
            "total_capital_and_reserves",
        ):
            self.assertIn(expected, codes, f"GB Balance Sheet should define line '{expected}'")

    async def test_gb_balance_sheet_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="gb_balance_sheet").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"],
                    f"GB Balance Sheet formula for '{line.code}' should validate: {line.formula}",
                )

    async def test_gb_balance_sheet_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="gb_balance_sheet").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(as_of_date=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "GB Balance Sheet should produce a report tree")

    async def test_gb_balance_sheet_has_no_auto_menu(self):
        """Statutory reports are surfaced via the curated Balance Sheet menu, not their
        own — so the GB Balance Sheet must be show_in_menu=false with no auto menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="gb_balance_sheet").first()
        self.assertFalse(rep.show_in_menu, "GB statutory Balance Sheet must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "GB statutory Balance Sheet must not auto-generate a menu")
