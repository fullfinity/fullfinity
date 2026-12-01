# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Tests for the India statutory report definitions (Schedule III, Companies Act 2013
Statement of Profit and Loss + Balance Sheet).

Validates that the DRAFT seed installs as a well-formed, runnable report — not that
the layout is statutorily signed off (that needs accountant review, see the data files).
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestInStatutoryReports(TestCase):
    async def test_in_profit_loss_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="in_profit_loss").first()
        self.assertIsNotNone(rep, "India statutory P&L should be seeded")
        self.assertTrue(rep.is_system, "India statutory P&L is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Profit & Loss")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # Schedule III Statement of Profit and Loss backbone
        for expected in (
            "revenue_from_operations",
            "other_income",
            "total_income",
            "total_expenses",
            "profit_before_tax",
            "profit_for_period",
        ):
            self.assertIn(expected, codes, f"India P&L should define line '{expected}'")

    async def test_in_profit_loss_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="in_profit_loss").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"], f"India P&L formula for '{line.code}' should validate: {line.formula}"
                )

    async def test_in_profit_loss_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="in_profit_loss").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(date_from=date(2024, 1, 1), date_to=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "India P&L should produce a report tree")

    async def test_in_balance_sheet_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="in_balance_sheet").first()
        self.assertIsNotNone(rep, "India statutory Balance Sheet should be seeded")
        self.assertTrue(
            rep.is_system, "India statutory Balance Sheet is a standard (is_system) report"
        )
        self.assertEqual(rep.report_kind, "Balance Sheet")
        self.assertEqual(rep.date_mode, "As of Date")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines if line.code}
        # Schedule III (Division I) Balance Sheet backbone: equity & liabilities first,
        # then assets; non-current before current; with both section totals.
        for expected in (
            "equity_and_liabilities",
            "shareholders_funds",
            "non_current_liabilities",
            "current_liabilities",
            "total_equity_and_liabilities",
            "assets",
            "non_current_assets",
            "current_assets",
            "total_assets",
        ):
            self.assertIn(expected, codes, f"India BS should define line '{expected}'")

    async def test_in_balance_sheet_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="in_balance_sheet").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"],
                    f"India BS formula for '{line.code}' should validate: {line.formula}",
                )

    async def test_in_balance_sheet_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="in_balance_sheet").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(as_of_date=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "India Balance Sheet should produce a report tree")

    async def test_in_balance_sheet_has_no_auto_menu(self):
        """Like the P&L, the statutory Balance Sheet is surfaced via the curated
        Balance Sheet menu, not its own — so show_in_menu=false, no auto menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="in_balance_sheet").first()
        self.assertFalse(
            rep.show_in_menu, "India statutory Balance Sheet must not carry its own menu"
        )
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(
            dup, "India statutory Balance Sheet must not auto-generate a menu"
        )

    async def test_in_report_has_no_auto_menu(self):
        """Statutory reports are surfaced via the curated P&L menu, not their own —
        so the India report must be show_in_menu=false with no auto-generated menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="in_profit_loss").first()
        self.assertFalse(rep.show_in_menu, "India statutory report must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "India statutory report must not auto-generate a menu")

    async def test_curated_menu_resolves_to_in_for_in_company(self):
        """The single curated Profit & Loss menu (report_type=profit_loss) must resolve to
        the India statutory report for a company whose fiscal_localization is l10n_in, and to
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
        in_module = await Module.filter(identifier="l10n_in").first()

        # Company filing under l10n_in → curated P&L resolves to the India statutory report.
        in_co = await Company.create(name="IN Co Resolve", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", in_module.id, in_co.id)
        in_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": in_co.id}
        )
        in_labels = _labels(await in_data.action_get_data())
        self.assertIn("Revenue from operations", in_labels, "India company should get the Schedule III P&L")

        # Company filing under a localization with NO statutory P&L → generic standard P&L
        # (no "Revenue from operations" line). Use the invoicing module as a stand-in
        # localization so the result is deterministic regardless of any global default.
        invoicing_module = await Module.filter(identifier="invoicing").first()
        plain_co = await Company.create(name="Plain Co Resolve IN", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", invoicing_module.id, plain_co.id)
        plain_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": plain_co.id}
        )
        plain_labels = _labels(await plain_data.action_get_data())
        self.assertNotIn(
            "Revenue from operations", plain_labels,
            "non-IN localization should get the generic P&L",
        )
        self.assertIn("Revenue", plain_labels, "generic P&L uses 'Revenue', not 'Revenue from operations'")
