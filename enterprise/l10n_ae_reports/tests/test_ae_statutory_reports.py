# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Tests for the UAE statutory report definitions (IFRS / IAS 1 Statement of
Profit or Loss, function-of-expense).

Validates that the DRAFT seed installs as a well-formed, runnable report — not that
the layout is statutorily signed off (that needs accountant review, see the data file).
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestAeStatutoryReports(TestCase):
    async def test_ae_profit_loss_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="ae_profit_loss").first()
        self.assertIsNotNone(rep, "AE statutory P&L should be seeded")
        self.assertTrue(rep.is_system, "AE statutory P&L is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Profit & Loss")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # IFRS / IAS 1 function-of-expense backbone
        for expected in (
            "revenue",
            "cost_of_sales",
            "gross_profit",
            "profit_before_tax",
            "tax_expense",
            "profit_for_year",
        ):
            self.assertIn(expected, codes, f"AE P&L should define line '{expected}'")

    async def test_ae_profit_loss_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="ae_profit_loss").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"], f"AE P&L formula for '{line.code}' should validate: {line.formula}"
                )

    async def test_ae_profit_loss_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="ae_profit_loss").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(date_from=date(2024, 1, 1), date_to=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "AE P&L should produce a report tree")

    # ---------------------------------------------------------------------
    # Balance Sheet (Statement of Financial Position, IFRS / IAS 1)
    # ---------------------------------------------------------------------
    async def test_ae_balance_sheet_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="ae_balance_sheet").first()
        self.assertIsNotNone(rep, "AE statutory Balance Sheet should be seeded")
        self.assertTrue(rep.is_system, "AE statutory Balance Sheet is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Balance Sheet")
        self.assertEqual(rep.date_mode, "As of Date", "Balance Sheet is an as-of (point-in-time) report")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # IAS 1 Statement of Financial Position backbone
        for expected in (
            "assets",
            "non_current_assets",
            "current_assets",
            "total_assets",
            "equity_liabilities",
            "equity_accounts",
            "retained_earnings",
            "total_equity",
            "non_current_liabilities",
            "current_liabilities",
            "total_liabilities",
            "total_equity_liabilities",
        ):
            self.assertIn(expected, codes, f"AE Balance Sheet should define line '{expected}'")

    async def test_ae_balance_sheet_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="ae_balance_sheet").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"],
                    f"AE Balance Sheet formula for '{line.code}' should validate: {line.formula}",
                )

    async def test_ae_balance_sheet_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="ae_balance_sheet").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(as_of_date=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "AE Balance Sheet should produce a report tree")

    async def test_ae_balance_sheet_has_no_auto_menu(self):
        """Like the P&L, the statutory Balance Sheet is surfaced via the curated
        Balance Sheet menu, not its own — so it must be show_in_menu=false with no
        auto-generated menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="ae_balance_sheet").first()
        self.assertFalse(rep.show_in_menu, "AE statutory Balance Sheet must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "AE statutory Balance Sheet must not auto-generate a menu")

    async def test_ae_report_has_no_auto_menu(self):
        """Statutory reports are surfaced via the curated P&L menu, not their own —
        so the AE report must be show_in_menu=false with no auto-generated menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="ae_profit_loss").first()
        self.assertFalse(rep.show_in_menu, "AE statutory report must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "AE statutory report must not auto-generate a menu")

    async def test_curated_menu_resolves_to_ae_for_ae_company(self):
        """The single curated Profit & Loss menu (report_type=profit_loss) must resolve to
        the UAE statutory report for a company whose fiscal_localization is l10n_ae, and to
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
        ae_module = await Module.filter(identifier="l10n_ae").first()

        # Company filing under l10n_ae → curated P&L resolves to the AE statutory report.
        ae_co = await Company.create(name="AE Co Resolve", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", ae_module.id, ae_co.id)
        ae_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": ae_co.id}
        )
        ae_labels = _labels(await ae_data.action_get_data())
        self.assertIn("Profit before tax", ae_labels, "AE company should get the IFRS P&L")

        # Company filing under a localization with NO statutory P&L → generic standard P&L
        # (no "Profit before tax" line). Use the invoicing module as a stand-in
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
        self.assertNotIn("Profit before tax", plain_labels, "non-AE localization should get the generic P&L")
        self.assertIn("Profit Before Tax", plain_labels, "generic P&L uses 'Profit Before Tax', not 'Profit before tax'")
