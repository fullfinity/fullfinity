# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Tests for the Brazilian statutory report definitions (DRE — Demonstração do
Resultado do Exercício, Lei 6.404/76).

Validates that the DRAFT seed installs as a well-formed, runnable report — not that
the layout is statutorily signed off (that needs accountant review, see the data file).
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestBrStatutoryReports(TestCase):
    async def test_br_profit_loss_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="br_profit_loss").first()
        self.assertIsNotNone(rep, "BR statutory P&L should be seeded")
        self.assertTrue(rep.is_system, "BR statutory P&L is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Profit & Loss")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # DRE (Lei 6.404/76) backbone
        for expected in (
            "net_revenue",
            "cost_of_sales",
            "gross_profit",
            "operating_result",
            "profit_before_tax",
            "net_income",
        ):
            self.assertIn(expected, codes, f"BR P&L should define line '{expected}'")

    async def test_br_profit_loss_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="br_profit_loss").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"], f"BR P&L formula for '{line.code}' should validate: {line.formula}"
                )

    async def test_br_profit_loss_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="br_profit_loss").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(date_from=date(2024, 1, 1), date_to=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "BR P&L should produce a report tree")

    async def test_br_balance_sheet_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="br_balance_sheet").first()
        self.assertIsNotNone(rep, "BR statutory Balance Sheet should be seeded")
        self.assertTrue(
            rep.is_system, "BR statutory Balance Sheet is a standard (is_system) report"
        )
        self.assertEqual(rep.report_kind, "Balance Sheet")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # Balanço Patrimonial (Lei 6.404/76, art. 178) backbone
        for expected in (
            "assets",
            "current_assets",
            "non_current_assets",
            "total_assets",
            "liabilities_equity",
            "current_liabilities",
            "non_current_liabilities",
            "equity",
            "total_liabilities_equity",
        ):
            self.assertIn(expected, codes, f"BR Balance Sheet should define line '{expected}'")

    async def test_br_balance_sheet_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="br_balance_sheet").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"],
                    f"BR Balance Sheet formula for '{line.code}' should validate: {line.formula}",
                )

    async def test_br_balance_sheet_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="br_balance_sheet").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(as_of_date=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "BR Balance Sheet should produce a report tree")

    async def test_br_report_has_no_auto_menu(self):
        """Statutory reports are surfaced via the curated P&L menu, not their own —
        so the BR report must be show_in_menu=false with no auto-generated menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="br_profit_loss").first()
        self.assertFalse(rep.show_in_menu, "BR statutory report must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "BR statutory report must not auto-generate a menu")

    async def test_curated_menu_resolves_to_br_for_br_company(self):
        """The single curated Profit & Loss menu (report_type=profit_loss) must resolve to
        the Brazilian statutory report for a company whose fiscal_localization is l10n_br, and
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
        br_module = await Module.filter(identifier="l10n_br").first()

        # Company filing under l10n_br → curated P&L resolves to the BR statutory report.
        br_co = await Company.create(name="BR Co Resolve", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", br_module.id, br_co.id)
        br_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": br_co.id}
        )
        br_labels = _labels(await br_data.action_get_data())
        self.assertIn(
            "Receita operacional líquida (Net revenue)", br_labels,
            "BR company should get the DRE (Lei 6.404/76) P&L"
        )

        # Company filing under a localization with NO statutory P&L → generic standard P&L
        # (no DRE line). Use the invoicing module as a stand-in localization so the
        # result is deterministic regardless of any global fiscal_localization default.
        invoicing_module = await Module.filter(identifier="invoicing").first()
        plain_co = await Company.create(name="Plain Co Resolve BR", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", invoicing_module.id, plain_co.id)
        plain_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": plain_co.id}
        )
        plain_labels = _labels(await plain_data.action_get_data())
        self.assertNotIn(
            "Receita operacional líquida (Net revenue)", plain_labels,
            "non-BR localization should get the generic P&L"
        )
        self.assertIn("Revenue", plain_labels, "generic P&L uses 'Revenue', not the DRE label")
