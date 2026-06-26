"""
Tests for the German statutory report definitions (§275 HGB Umsatzkostenverfahren P&L
and §266 HGB Bilanz / Balance Sheet).

Validates that the DRAFT seed installs as a well-formed, runnable report — not that
the layout is statutorily signed off (that needs accountant review, see the data file).
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestDeStatutoryReports(TestCase):
    async def test_de_profit_loss_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="de_profit_loss").first()
        self.assertIsNotNone(rep, "DE statutory P&L should be seeded")
        self.assertTrue(rep.is_system, "DE statutory P&L is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Profit & Loss")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # §275 Abs. 3 HGB (Umsatzkostenverfahren) backbone
        for expected in (
            "umsatzerloese",
            "herstellungskosten",
            "bruttoergebnis",
            "betriebsergebnis",
            "ergebnis_vor_steuern",
            "jahresueberschuss",
        ):
            self.assertIn(expected, codes, f"DE P&L should define line '{expected}'")

    async def test_de_profit_loss_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="de_profit_loss").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"], f"DE P&L formula for '{line.code}' should validate: {line.formula}"
                )

    async def test_de_profit_loss_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="de_profit_loss").first()
        tree = await rep.run(date_from=date(2024, 1, 1), date_to=date(2024, 12, 31))
        self.assertIsNotNone(tree, "DE P&L should produce a report tree")

    async def test_de_balance_sheet_seeded_and_well_formed(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="de_balance_sheet").first()
        self.assertIsNotNone(rep, "DE statutory Balance Sheet should be seeded")
        self.assertTrue(rep.is_system, "DE statutory Balance Sheet is a standard (is_system) report")
        self.assertEqual(rep.report_kind, "Balance Sheet")
        self.assertEqual(rep.date_mode, "As of Date", "DE Balance Sheet is an as-of report")

        await rep.fetch_related("lines")
        codes = {line.code for line in rep.lines}
        # §266 HGB (Bilanz) backbone — Aktiva (non-current before current) and Passiva.
        for expected in (
            "aktiva",
            "anlagevermoegen",
            "umlaufvermoegen",
            "summe_aktiva",
            "passiva",
            "eigenkapital",
            "langfristige_verbindlichkeiten",
            "kurzfristige_verbindlichkeiten",
            "summe_passiva",
        ):
            self.assertIn(expected, codes, f"DE Balance Sheet should define line '{expected}'")

    async def test_de_balance_sheet_formulas_validate(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="de_balance_sheet").first()
        await rep.fetch_related("lines")
        for line in rep.lines:
            if line.engine == "formula":
                result = await rep.validate_formula(line.formula)
                self.assertTrue(
                    result["ok"],
                    f"DE Balance Sheet formula for '{line.code}' should validate: {line.formula}",
                )

    async def test_de_balance_sheet_runs(self):
        FinancialReport = get_model("FinancialReport")
        rep = await FinancialReport.filter(code="de_balance_sheet").first()
        tree = await rep.run(as_of_date=date(2024, 12, 31))
        self.assertIsNotNone(tree, "DE Balance Sheet should produce a report tree")

    async def test_de_report_has_no_auto_menu(self):
        """Statutory reports are surfaced via the curated P&L menu, not their own —
        so the DE report must be show_in_menu=false with no auto-generated menu."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        rep = await FinancialReport.filter(code="de_profit_loss").first()
        self.assertFalse(rep.show_in_menu, "DE statutory report must not carry its own menu")
        dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        self.assertIsNone(dup, "DE statutory report must not auto-generate a menu")

    async def test_curated_menu_resolves_to_de_for_de_company(self):
        """The single curated Profit & Loss menu (report_type=profit_loss) must resolve to
        the German statutory report for a company whose fiscal_localization is l10n_de, and to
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
        de_module = await Module.filter(identifier="l10n_de").first()

        # Company filing under l10n_de → curated P&L resolves to the DE statutory report.
        de_co = await Company.create(name="DE Co Resolve", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", de_module.id, de_co.id)
        de_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": de_co.id}
        )
        de_labels = _labels(await de_data.action_get_data())
        self.assertIn("Umsatzerlöse (Revenue)", de_labels, "DE company should get the §275 HGB P&L")

        # Company filing under a localization with NO statutory P&L → generic standard P&L
        # (no "Umsatzerlöse" line). Use the invoicing module as a stand-in localization so the
        # result is deterministic regardless of any global fiscal_localization default.
        invoicing_module = await Module.filter(identifier="invoicing").first()
        plain_co = await Company.create(name="Plain Co Resolve", currency=usd.id)
        await CompanyConfig.set_value("fiscal_localization", invoicing_module.id, plain_co.id)
        plain_data = await FinancialReportData.new(
            {"report_type": "Profit & Loss", "date_from": date(2024, 1, 1),
             "date_to": date(2024, 12, 31), "company": plain_co.id}
        )
        plain_labels = _labels(await plain_data.action_get_data())
        self.assertNotIn("Umsatzerlöse (Revenue)", plain_labels, "non-DE localization should get the generic P&L")
        self.assertIn("Revenue", plain_labels, "generic P&L uses 'Revenue', not 'Umsatzerlöse'")
