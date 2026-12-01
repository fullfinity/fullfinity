# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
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
        company = await get_model("Company").filter().first()
        tree = await rep.run(date_from=date(2024, 1, 1), date_to=date(2024, 12, 31), company_id=company.id)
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
        company = await get_model("Company").filter().first()
        tree = await rep.run(as_of_date=date(2024, 12, 31), company_id=company.id)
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


class TestDeStatementsOnTheDatevCharts(TestCase):
    """The statements of a company on SKR 03 and of one on SKR 04 — the same bookings to the
    same shared accounts, numbered differently — come out the same: each DATEV account carries
    the type that puts it on its §266/§275 line, in both charts."""

    def _labels(self, nodes, out=None):
        out = {} if out is None else out
        for node in nodes or []:
            if node.get("label"):
                out.setdefault(node["label"], node.get("amount"))
            self._labels(node.get("children"), out)
        return out

    async def _books(self, chart_identifier):
        import os

        import yaml

        from fullfinity.engine.base import as_company, elevate

        Company, Account = get_model("Company"), get_model("Account")
        germany = await get_model("Country").filter(code="DEU").first()
        eur = await get_model("Currency").filter(name="EUR").include_archived().first()
        module = await get_model("Module").filter(identifier="l10n_de").first()
        chart = await get_model("AccountChart").filter(identifier=chart_identifier).first()
        company = (await Company.create(name=f"Bilanz {chart_identifier}", currency=eur.id, country=germany.id))[0]
        await get_model("CompanyConfig").set_value("account_chart", chart.id, company.id)
        with elevate():
            await get_model("Configuration").adopt_localization(module, company.id)
        # Interest on short-term debt: DATEV 2110 in SKR 03, found by its number there.
        skr03 = yaml.safe_load(open(os.path.join(module.path, "charts", "skr03.yaml")))
        interest = next(e["identifier"] for e in skr03 if str(e["code"]) == "2110")
        bookings = [
            ("checking_account", "owners_equity", 10000.0),
            ("property_plant_equipment", "checking_account", 6000.0),
            ("accounts_receivable", "revenue_product_sales", 1000.0),
            ("accounts_receivable", "vat_payable_19", 190.0),
            ("cost_of_goods_sold", "checking_account", 400.0),
            ("salaries_wages", "checking_account", 300.0),
            ("depreciation_expense", "property_plant_equipment", 100.0),
            (interest, "checking_account", 50.0),
            ("checking_account", "long_term_loans", 2000.0),
            ("checking_account", "other_income", 80.0),
        ]
        with elevate():
            accounts = {a.identifier: a for a in await Account.filter(
                identifier__in=list({i for b in bookings for i in b[:2]})).all()}
        journal = await get_model("Journal").resolve_default(company.id, "Miscellaneous")
        with as_company(company.id):
            for debit, credit, amount in bookings:
                entry = (await get_model("JournalEntry").create(
                    date=date(2026, 6, 30), journal=journal.id, currency=eur.id, state="Draft",
                ))[0]
                await get_model("JournalEntryLine").create([
                    {"entry": entry.id, "account": accounts[debit].id, "debit": amount, "credit": 0.0, "label": "x"},
                    {"entry": entry.id, "account": accounts[credit].id, "debit": 0.0, "credit": amount, "label": "x"},
                ])
                await entry.post()
        FinancialReport = get_model("FinancialReport")
        balance = await (await FinancialReport.filter(code="de_balance_sheet").first()).run(
            as_of_date=date(2026, 12, 31), company_id=company.id)
        profit = await (await FinancialReport.filter(code="de_profit_loss").first()).run(
            date_from=date(2026, 1, 1), date_to=date(2026, 12, 31), company_id=company.id)
        return self._labels(balance.get("sections")), self._labels(profit.get("sections"))

    async def test_both_charts_give_the_same_statements(self):
        statements = {chart: await self._books(chart) for chart in ("de_chart_skr03", "de_chart_skr04")}

        def lines(labels):
            # The statement's own lines; the account rows under them carry each chart's numbers.
            return {label: amount for label, amount in labels.items() if not label[:4].isdigit()}

        (balance03, profit03), (balance04, profit04) = statements["de_chart_skr03"], statements["de_chart_skr04"]
        self.assertEqual((lines(balance04), lines(profit04)), (lines(balance03), lines(profit03)))
        self.assertEqual((balance03.get("1200 Bank"), balance04.get("1800 Bank")), (5330.0, 5330.0))
        self.assertEqual((profit03.get("8400 Erlöse 19 % USt"), profit04.get("4400 Erlöse 19 % USt")), (1000.0, 1000.0))
        balance, profit = balance03, profit03
        self.assertEqual(balance["A. Anlagevermögen (Non-current assets)"], 5900.0)
        self.assertEqual(balance["B. Umlaufvermögen (Current assets)"], 6520.0)       # cash 5,330 + receivable 1,190
        self.assertEqual(balance["Summe Aktiva (Total assets)"], 12420.0)
        self.assertEqual(balance["Summe Passiva (Total equity & liabilities)"], 12420.0)
        self.assertEqual(balance["B./C. Langfristige Verbindlichkeiten (Non-current liabilities)"], 2000.0)
        self.assertEqual(balance["B./C. Kurzfristige Verbindlichkeiten (Current liabilities)"], 190.0)
        self.assertEqual(profit["Umsatzerlöse (Revenue)"], 1000.0)
        self.assertEqual(abs(profit["Herstellungskosten (Cost of sales)"]), 400.0)
        self.assertEqual(abs(profit["Abschreibungen (Depreciation)"]), 100.0)
        self.assertEqual(abs(profit["Zinsen und ähnliche Aufwendungen (Interest and similar expenses)"]), 50.0)
        self.assertEqual(profit["Sonstige betriebliche Erträge (Other operating income)"], 80.0)
        self.assertEqual(profit["Jahresüberschuss / Jahresfehlbetrag (Net income)"], 230.0)
