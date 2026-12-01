# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Tests for the US statutory report definitions (US GAAP multi-step income statement).

Validates that the DRAFT seed installs as a well-formed, runnable report — not that
the layout is statutorily signed off (that needs accountant review, see the data file).
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestUsStatutoryReports(TestCase):
    async def test_us_profit_loss_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="us_profit_loss").first()
        self.assertIsNotNone(rep, "US statutory P&L should be seeded")
        self.assertTrue(rep.is_system, "US statutory P&L is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Profit & Loss")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # US GAAP multi-step income statement backbone
        for expected in (
            "net_sales",
            "cost_of_goods_sold",
            "gross_profit",
            "operating_income",
            "income_before_income_taxes",
            "net_income",
        ):
            self.assertIn(expected, codes, f"US P&L should define line '{expected}'")

    async def test_us_profit_loss_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="us_profit_loss").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"], f"US P&L formula for '{line.code}' should validate: {line.formula}"
                )

    async def test_us_profit_loss_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="us_profit_loss").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(date_from=date(2024, 1, 1), date_to=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "US P&L should produce a report tree")

    async def test_us_report_has_no_auto_menu(self):
        """Statutory reports are surfaced via the curated P&L menu, not their own —
        so the US report must be show_in_menu=false with no auto-generated menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="us_profit_loss").first()
        self.assertFalse(rep.show_in_menu, "US statutory report must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "US statutory report must not auto-generate a menu")

    async def test_us_balance_sheet_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="us_balance_sheet").first()
        self.assertIsNotNone(rep, "US statutory Balance Sheet should be seeded")
        self.assertTrue(rep.is_system, "US statutory Balance Sheet is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Balance Sheet")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # US GAAP classified balance sheet backbone (current items first; total assets ==
        # total liabilities and stockholders' equity).
        for expected in (
            "current_assets",
            "total_current_assets",
            "non_current_assets",
            "total_assets",
            "current_liabilities",
            "total_current_liabilities",
            "long_term_liabilities",
            "total_liabilities",
            "equity_accounts",
            "retained_earnings",
            "total_stockholders_equity",
            "total_liabilities_equity",
        ):
            self.assertIn(expected, codes, f"US BS should define line '{expected}'")

    async def test_us_balance_sheet_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="us_balance_sheet").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"], f"US BS formula for '{line.code}' should validate: {line.formula}"
                )

    async def test_us_balance_sheet_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="us_balance_sheet").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(as_of_date=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "US BS should produce a report tree")
