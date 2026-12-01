# SPDX-License-Identifier: Apache-2.0
"""DATEV's SKR 03 and SKR 04: two numberings of the same accounts, one adopted per company.

- The chart files: every account has one identifier in both, the role accounts the engine
  resolves are in both, the accounts the taxes post to are seeded exactly as SKR 03 numbers them.
- A company keeps SKR 03 until it chooses SKR 04; two companies on different charts see their
  own numbers on the same shared accounts, and every account role resolves inside their chart.
- Switching renumbers the company's accounts and retires the unused ones only the old chart had.
- A database that adopted the earlier, 57-account chart is renumbered onto SKR 03 by the
  upgrade, keeping what the company edited, and its self-assessed taxes move to DATEV's
  automatic accounts.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_de -k test_charts
"""

import os

import yaml

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.invoicing.models.account import ACCOUNT_TYPES

PACK = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
INVOICING = os.path.join(os.path.dirname(PACK), "invoicing")


def _load(*parts):
    return yaml.safe_load(open(os.path.join(*parts))) or []


def _chart(name):
    return {e["identifier"]: e for e in _load(PACK, "charts", name) if e.get("data_type") == "Account"}


def _role_accounts():
    """The account every role the engine resolves (Account.resolve_role) binds to by default."""
    return {
        role["default_account_identifier"]
        for role in _load(INVOICING, "data", "account_roles.yaml")
        if isinstance(role, dict) and role.get("default_account_identifier")
    }


class ChartFilesTest(TestCase):
    async def test_both_charts_are_complete_and_well_formed(self):
        for name in ("skr03.yaml", "skr04.yaml"):
            entries = [e for e in _load(PACK, "charts", name) if e.get("data_type") == "Account"]
            self.assertGreater(len(entries), 1200, name)
            codes = [str(e["code"]) for e in entries]
            self.assertEqual(len(codes), len(set(codes)), f"{name}: a number used twice")
            identifiers = [e["identifier"] for e in entries]
            self.assertEqual(len(identifiers), len(set(identifiers)), f"{name}: an identifier used twice")
            self.assertEqual([e["identifier"] for e in entries if e["type"] not in ACCOUNT_TYPES], [], name)
            self.assertTrue(all(len(str(c)) == 4 and str(c).isdigit() for c in codes), name)

    async def test_the_two_charts_number_the_same_accounts(self):
        skr03, skr04 = _chart("skr03.yaml"), _chart("skr04.yaml")
        shared = set(skr03) & set(skr04)
        # DATEV's own numberings differ in a few accounts that exist in one chart only.
        self.assertGreater(len(shared), 1200)
        self.assertLess(len(set(skr03) ^ set(skr04)), 120)
        # The same account is the same kind of account in both.
        self.assertEqual([i for i in shared if skr03[i]["type"] != skr04[i]["type"]], [])
        self.assertEqual(
            {i: (skr03[i]["code"], skr04[i]["code"]) for i in
             ("cash_in_hand", "checking_account", "accounts_receivable", "accounts_payable",
              "vat_input_19", "vat_payable_19", "revenue_product_sales", "cost_of_goods_sold")},
            {"cash_in_hand": ("1000", "1600"), "checking_account": ("1200", "1800"),
             "accounts_receivable": ("1400", "1200"), "accounts_payable": ("1600", "3300"),
             "vat_input_19": ("1576", "1406"), "vat_payable_19": ("1776", "3806"),
             "revenue_product_sales": ("8400", "4400"), "cost_of_goods_sold": ("3200", "5200")},
        )

    async def test_every_role_account_is_in_both_charts(self):
        roles = _role_accounts()
        for name in ("skr03.yaml", "skr04.yaml"):
            self.assertEqual(sorted(roles - set(_chart(name))), [], name)

    async def test_the_seeded_tax_accounts_are_the_skr03_entries(self):
        """The taxes name their accounts before any company adopts a chart, so those accounts
        are seeded — as SKR 03 numbers them, and present in SKR 04 too."""
        skr03, skr04 = _chart("skr03.yaml"), _chart("skr04.yaml")
        seeded = {e["identifier"]: e for e in _load(PACK, "data", "tax_accounts.yaml")}
        for identifier, entry in seeded.items():
            self.assertIn(identifier, skr04)
            self.assertEqual(
                {k: entry[k] for k in ("code", "name", "type", "reconcile")},
                {k: skr03[identifier][k] for k in ("code", "name", "type", "reconcile")},
                identifier,
            )
        posted_to = set()
        for entry in _load(PACK, "data", "taxes.yaml"):
            for key in ("account", "refund_account", "self_assessed_account"):
                if entry.get(key):
                    posted_to.add(entry[key])
        self.assertEqual(sorted(posted_to - set(seeded)), [])


class ChartAdoptionTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.module = await get_model("Module").filter(identifier="l10n_de").first()
        self.germany = await get_model("Country").filter(code="DEU").first()
        self.eur = await get_model("Currency").filter(name="EUR").include_archived().first()
        self.skr03 = await get_model("AccountChart").filter(identifier="de_chart_skr03").first()
        self.skr04 = await get_model("AccountChart").filter(identifier="de_chart_skr04").first()

    async def _company(self, name, chart=None):
        company = (await get_model("Company").create(name=name, currency=self.eur.id, country=self.germany.id))[0]
        if chart is not None:
            await get_model("CompanyConfig").set_value("account_chart", chart.id, company.id)
        with elevate():
            await get_model("Configuration").adopt_localization(self.module, company.id)
        return company

    async def _codes(self, company, identifiers):
        Account = get_model("Account")
        with as_company(company.id):
            accounts = await Account.filter(identifier__in=list(identifiers)).all()
            return {a.identifier: a.display_code for a in accounts}

    async def test_a_company_keeps_skr03_until_it_chooses(self):
        self.assertEqual(await get_model("AccountChart").for_company(self.module, (await self._company("Erste GmbH")).id), self.skr03)

    async def test_two_companies_see_their_own_chart_on_the_same_accounts(self):
        skr03_co = await self._company("Prozess GmbH")
        skr04_co = await self._company("Abschluss GmbH", self.skr04)
        names = ("checking_account", "accounts_receivable", "vat_input_19", "tax_payable", "salaries_wages")
        self.assertEqual(await self._codes(skr03_co, names), {
            "checking_account": "1200", "accounts_receivable": "1400", "vat_input_19": "1576",
            "tax_payable": "1770", "salaries_wages": "4100",
        })
        self.assertEqual(await self._codes(skr04_co, names), {
            "checking_account": "1800", "accounts_receivable": "1200", "vat_input_19": "1406",
            "tax_payable": "3800", "salaries_wages": "6000",
        })
        # The whole chart is the company's, and nothing of the other chart is.
        with as_company(skr04_co.id):
            linked = {
                row.account_id for row in await get_model("FkAccountCompany").filter(company__id=skr04_co.id).all()
            }
        with elevate():
            chart = {a.id: a.identifier for a in await get_model("Account").filter(
                identifier__in=list(_chart("skr04.yaml"))).all()}
            only03 = await get_model("Account").filter(
                identifier__in=sorted(set(_chart("skr03.yaml")) - set(_chart("skr04.yaml")))).all()
        self.assertEqual(len(chart), len(_chart("skr04.yaml")))
        self.assertTrue(set(chart) <= linked)
        self.assertEqual([a.identifier for a in only03 if a.id in linked], [])

    async def test_every_role_resolves_inside_the_companys_chart(self):
        for chart_record, chart_file in ((self.skr03, "skr03.yaml"), (self.skr04, "skr04.yaml")):
            company = await self._company(f"Rollen {chart_file}", chart_record)
            chart = _chart(chart_file)
            Account = get_model("Account")
            wrong = {}
            resolved = {}
            for role in await get_model("AccountRole").filter(default_account_identifier__in=list(_role_accounts())).all():
                with as_company(company.id):
                    account = await Account.resolve_role(role.identifier, company_id=company.id, required=False)
                resolved[role.identifier] = account.identifier if account else None
                if resolved[role.identifier] != role.default_account_identifier:
                    wrong[role.identifier] = (resolved[role.identifier], role.default_account_identifier)
            codes = await self._codes(company, {i for i in resolved.values() if i})
            wrong.update({
                identifier: (code, chart[identifier]["code"])
                for identifier, code in codes.items() if code != chart[identifier]["code"]
            })
            self.assertEqual(wrong, {}, f"{chart_file}: {wrong}")

    async def test_switching_to_skr04_renumbers_the_accounts(self):
        company = await self._company("Wechsel GmbH")
        only03 = sorted(set(_chart("skr03.yaml")) - set(_chart("skr04.yaml")))
        await get_model("CompanyConfig").set_value("account_chart", self.skr04.id, company.id)
        with elevate():
            await get_model("Account").apply_localization_chart(self.module, company.id)
        self.assertEqual(
            await self._codes(company, ("checking_account", "accounts_payable", "default_expense")),
            {"checking_account": "1800", "accounts_payable": "3300", "default_expense": "6300"},
        )
        # What only SKR 03 had, and nothing was posted to, is no longer the company's.
        self.assertEqual(await self._codes(company, only03), {})


class ChartUpgradeTest(TestCase):
    async def test_an_earlier_adopter_is_renumbered_onto_skr03(self):
        from fullfinity.engine.middleware import set_param
        from fullfinity.modules.l10n_de import _adopt_datev_charts_and_full_ustva
        from fullfinity.modules.l10n_de._previous_chart import PREVIOUS_CHART

        module = await get_model("Module").filter(identifier="l10n_de").first()
        eur = await get_model("Currency").filter(name="EUR").include_archived().first()
        company = (await get_model("Company").create(name="Alt GmbH", currency=eur.id))[0]
        Account, Fk, Tax, Distribution = (
            get_model("Account"), get_model("FkAccountCompany"), get_model("Tax"), get_model("TaxDistribution"),
        )
        with elevate():
            await get_model("Configuration").adopt_localization(module, company.id)
            # The database as the earlier pack left it: its numbers on the old accounts, nothing
            # else of the chart, and the self-assessed taxes on the plain VAT accounts.
            old = {a.id: PREVIOUS_CHART[a.identifier] for a in await Account.filter(identifier__in=list(PREVIOUS_CHART)).all()}
            with as_company(company.id):
                for row in await Fk.filter(company__id=company.id).all():
                    if row.account_id in old:
                        await row.update(code=old[row.account_id][0], name=old[row.account_id][1])
                    else:
                        await row.delete()
                bank = await Account.filter(identifier="checking_account").first()
                edited = await Fk.filter(account__id=bank.id, company__id=company.id).first()
                await edited.update(code="1210", name="Sparkasse München")
            plain_in = await Account.filter(identifier="vat_input_19").first()
            plain_owed = await Account.filter(identifier="vat_payable_19").first()
            tax = await Tax.filter(identifier="de_input_ig_erwerb_19").first()
            await tax.update(self_assessed_account=plain_owed.id)
            line = await Distribution.filter(identifier="de_input_ig_erwerb_19_distribution").first()
            await line.update(account=plain_in.id, refund_account=plain_in.id)

        await set_param("l10n_de_datev_charts_ustva_2026", "false")
        await _adopt_datev_charts_and_full_ustva()

        with as_company(company.id):
            accounts = {a.identifier: a for a in await Account.filter(identifier__in=[
                "checking_account", "tax_payable", "outstanding_receipts", "suspense_account",
                "customer_down_payments", "de_vat_input_ig_19"]).all()}
        self.assertEqual(
            {k: (a.display_code, a.display_name) for k, a in accounts.items()},
            {
                "checking_account": ("1210", "Sparkasse München"),        # the company's own edit
                "tax_payable": ("1770", "Umsatzsteuer"),                   # was "1750 Körperschaftsteuer"
                "outstanding_receipts": ("1360", "Geldtransit"),
                "suspense_account": ("1792", "Sonstige Verrechnungskonten (Interimskonten)"),
                "customer_down_payments": ("1710", "Erhaltene Anzahlungen auf Bestellungen (Verbindlichkeiten)"),
                "de_vat_input_ig_19": ("1574", "Abziehbare Vorsteuer aus innergemeinschaftlichem Erwerb 19 %"),
            },
        )
        with as_company(company.id):
            linked = await Fk.filter(company__id=company.id).all()
        self.assertGreaterEqual(len(linked), len(_chart("skr03.yaml")))
        tax = await Tax.filter(identifier="de_input_ig_erwerb_19").prefetch_related("self_assessed_account").first()
        line = await Distribution.filter(identifier="de_input_ig_erwerb_19_distribution").prefetch_related("account").first()
        self.assertEqual((tax.self_assessed_account.identifier, line.account.identifier),
                         ("de_vat_payable_ig_19", "de_vat_input_ig_19"))
