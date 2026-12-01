# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Tests for the French statutory report definitions (PCG Compte de résultat P&L and
PCG Bilan balance sheet).

Validates that the DRAFT seed installs as a well-formed, runnable report — not that
the layout is statutorily signed off (that needs accountant review, see the data file).
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestFrStatutoryReports(TestCase):
    async def test_fr_profit_loss_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="fr_profit_loss").first()
        self.assertIsNotNone(rep, "FR statutory P&L should be seeded")
        self.assertTrue(rep.is_system, "FR statutory P&L is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Profit & Loss")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # PCG Compte de résultat backbone
        for expected in (
            "chiffre_affaires",
            "cout_des_ventes",
            "marge_brute",
            "resultat_exploitation",
            "resultat_avant_impot",
            "resultat_net",
        ):
            self.assertIn(expected, codes, f"FR P&L should define line '{expected}'")

    async def test_fr_profit_loss_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="fr_profit_loss").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"], f"FR P&L formula for '{line.code}' should validate: {line.formula}"
                )

    async def test_fr_profit_loss_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="fr_profit_loss").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(date_from=date(2024, 1, 1), date_to=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "FR P&L should produce a report tree")

    async def test_fr_report_has_no_auto_menu(self):
        """Statutory reports are surfaced via the curated P&L menu, not their own —
        so the FR report must be show_in_menu=false with no auto-generated menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="fr_profit_loss").first()
        self.assertFalse(rep.show_in_menu, "FR statutory report must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "FR statutory report must not auto-generate a menu")

    # --- PCG Bilan (Balance Sheet) -------------------------------------------------
    async def test_fr_balance_sheet_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="fr_balance_sheet").first()
        self.assertIsNotNone(rep, "FR statutory Balance Sheet should be seeded")
        self.assertTrue(rep.is_system, "FR statutory Balance Sheet is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Balance Sheet")
        self.assertEqual(rep.date_mode, "As of Date")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # PCG Bilan backbone — Actif / Passif sides and totals.
        for expected in (
            "actif_immobilise",
            "actif_circulant",
            "total_actif",
            "capitaux_propres",
            "resultat_exercice",
            "dettes_long_terme",
            "dettes_court_terme",
            "total_passif",
        ):
            self.assertIn(expected, codes, f"FR Balance Sheet should define line '{expected}'")

    async def test_fr_balance_sheet_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="fr_balance_sheet").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"],
                    f"FR Balance Sheet formula for '{line.code}' should validate: {line.formula}",
                )

    async def test_fr_balance_sheet_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="fr_balance_sheet").first()
        company = await get_model("Company").filter().first()
        tree = await rep.run(as_of_date=date(2024, 12, 31), company_id=company.id)
        self.assertIsNotNone(tree, "FR Balance Sheet should produce a report tree")

    async def test_fr_balance_sheet_has_no_auto_menu(self):
        """Statutory reports are surfaced via the curated Balance Sheet menu, not their own —
        so the FR Balance Sheet must be show_in_menu=false with no auto-generated menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="fr_balance_sheet").first()
        self.assertFalse(rep.show_in_menu, "FR statutory Balance Sheet must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "FR statutory Balance Sheet must not auto-generate a menu")

    async def test_curated_menu_resolves_to_fr_for_fr_company(self):
        """The single curated Profit & Loss menu (report_type=profit_loss) must resolve to
        the French statutory report for a company whose fiscal_localization is l10n_fr, and to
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
        fr_module = await Module.filter(identifier="l10n_fr").first()

        # Company filing under l10n_fr → curated P&L resolves to the FR statutory report.
        fr_co = await Company.create(name="FR Co Resolve", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", fr_module.id, fr_co.id)
        fr_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": fr_co.id}
        )
        fr_labels = _labels(await fr_data.action_get_data())
        self.assertIn("Chiffre d'affaires (Revenue)", fr_labels, "FR company should get the PCG Compte de résultat P&L")

        # Company filing under a localization with NO statutory P&L → generic standard P&L
        # (no "Chiffre d'affaires" line). Use the invoicing module as a stand-in localization so the
        # result is deterministic regardless of any global fiscal_localization default.
        invoicing_module = await Module.filter(identifier="invoicing").first()
        plain_co = await Company.create(name="Plain Co Resolve FR", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", invoicing_module.id, plain_co.id)
        plain_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": plain_co.id}
        )
        plain_labels = _labels(await plain_data.action_get_data())
        self.assertNotIn("Chiffre d'affaires (Revenue)", plain_labels, "non-FR localization should get the generic P&L")
        self.assertIn("Revenue", plain_labels, "generic P&L uses 'Revenue', not 'Chiffre d'affaires'")
