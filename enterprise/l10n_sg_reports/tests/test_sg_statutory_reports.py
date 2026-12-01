# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Tests for the Singapore statutory report definitions (SFRS function-of-expense P&L).

Validates that the DRAFT seed installs as a well-formed, runnable report — not that
the layout is statutorily signed off (that needs accountant review, see the data file).
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestSgStatutoryReports(TestCase):
    async def test_sg_profit_loss_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="sg_profit_loss").first()
        self.assertIsNotNone(rep, "SG statutory P&L should be seeded")
        self.assertTrue(rep.is_system, "SG statutory P&L is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Profit & Loss")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # SFRS function-of-expense backbone
        for expected in (
            "revenue",
            "cost_of_sales",
            "gross_profit",
            "profit_before_tax",
            "income_tax",
            "profit_for_year",
        ):
            self.assertIn(expected, codes, f"SG P&L should define line '{expected}'")

    async def test_sg_profit_loss_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="sg_profit_loss").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"], f"SG P&L formula for '{line.code}' should validate: {line.formula}"
                )

    async def test_sg_profit_loss_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="sg_profit_loss").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(date_from=date(2024, 1, 1), date_to=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "SG P&L should produce a report tree")

    async def test_sg_report_has_no_auto_menu(self):
        """Statutory reports are surfaced via the curated P&L menu, not their own —
        so the SG report must be show_in_menu=false with no auto-generated menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="sg_profit_loss").first()
        self.assertFalse(rep.show_in_menu, "SG statutory report must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "SG statutory report must not auto-generate a menu")

    # ------------------------------------------------------------------
    # Singapore statutory Balance Sheet (SFRS / IAS 1 Statement of Financial Position)
    # ------------------------------------------------------------------
    async def test_sg_balance_sheet_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="sg_balance_sheet").first()
        self.assertIsNotNone(rep, "SG statutory Balance Sheet should be seeded")
        self.assertTrue(rep.is_system, "SG statutory Balance Sheet is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Balance Sheet")
        self.assertEqual(rep.date_mode, "As of Date", "Balance Sheet is an as-of-date statement")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # SFRS / IAS 1 Statement of Financial Position backbone
        for expected in (
            "assets",
            "non_current_assets",
            "current_assets",
            "total_assets",
            "equity_and_liabilities",
            "equity",
            "retained_earnings",
            "non_current_liabilities",
            "current_liabilities",
            "total_equity",
            "total_liabilities",
            "total_equity_liabilities",
        ):
            self.assertIn(expected, codes, f"SG Balance Sheet should define line '{expected}'")

    async def test_sg_balance_sheet_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="sg_balance_sheet").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"],
                    f"SG Balance Sheet formula for '{line.code}' should validate: {line.formula}",
                )

    async def test_sg_balance_sheet_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="sg_balance_sheet").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(as_of_date=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "SG Balance Sheet should produce a report tree")

    async def test_sg_balance_sheet_has_no_auto_menu(self):
        """Statutory reports are surfaced via the curated Balance Sheet menu, not their own —
        so the SG Balance Sheet must be show_in_menu=false with no auto-generated menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="sg_balance_sheet").first()
        self.assertFalse(rep.show_in_menu, "SG statutory Balance Sheet must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "SG statutory Balance Sheet must not auto-generate a menu")

    async def test_curated_menu_resolves_to_sg_for_sg_company(self):
        """The single curated Profit & Loss menu (report_type=profit_loss) must resolve to
        the Singapore statutory report for a company whose fiscal_localization is l10n_sg, and
        to the generic report otherwise — keyed on fiscal_localization, not country."""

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
        sg_module = await Module.filter(identifier="l10n_sg").first()

        # Company filing under l10n_sg → curated P&L resolves to the SG statutory report.
        sg_co = await Company.create(name="SG Co Resolve", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", sg_module.id, sg_co.id)
        sg_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": sg_co.id}
        )
        sg_labels = _labels(await sg_data.action_get_data())
        self.assertIn("Profit for the year", sg_labels, "SG company should get the SFRS P&L")

        # Company filing under a localization with NO statutory P&L → generic standard P&L
        # (no "Profit for the year" line). Use the invoicing module as a stand-in localization
        # so the result is deterministic regardless of any global fiscal_localization default.
        invoicing_module = await Module.filter(identifier="invoicing").first()
        plain_co = await Company.create(name="Plain Co Resolve", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", invoicing_module.id, plain_co.id)
        plain_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": plain_co.id}
        )
        plain_labels = _labels(await plain_data.action_get_data())
        self.assertNotIn("Profit for the year", plain_labels, "non-SG localization should get the generic P&L")
        self.assertIn("Net Profit", plain_labels, "generic P&L uses 'Net Profit', not 'Profit for the year'")
