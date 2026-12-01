# SPDX-License-Identifier: Apache-2.0
"""Brazil localization — the data pack loads, and everything it points at exists.

A localization is data, not logic, and that is exactly why it fails quietly. The
pack declares its defaults in `fiscal_defaults.yaml` by *identifier*; nothing
checks that those identifiers resolve to real records. A typo — or a tax renamed
in a later edit — leaves the reference dangling, and adopting the localization
then writes nothing at all. The company ends up with no default sale tax and no
error anywhere: invoices are simply raised untaxed until someone notices on a
return.

These tests are therefore mostly integrity checks: every identifier the pack
promises is present, the tax distributions land on real accounts, and adoption
actually writes the company's configuration.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_br
"""

from pathlib import Path

import yaml

from fullfinity.engine.base import get_model, elevate
from fullfinity.engine.testing import TestCase

MODULE_ROOT = Path(__file__).resolve().parent.parent
MODULE_ID = "l10n_br"


class L10nBrTestBase(TestCase):
    async def setUp(self):
        self.Account = get_model("Account")
        self.Tax = get_model("Tax")
        self.TaxDistribution = get_model("TaxDistribution")
        self.PaymentTerm = get_model("PaymentTerm")
        self.Company = get_model("Company")
        self.CompanyConfig = get_model("CompanyConfig")
        # Adoption takes the Module RECORD (it reads the pack's files off
        # `module.path`), not the identifier string.
        self.module = await get_model("Module").filter(identifier=MODULE_ID).first()

    def _fiscal_defaults(self):
        return yaml.safe_load((MODULE_ROOT / "fiscal_defaults.yaml").read_text()) or {}

    def _seed_records(self, filename):
        return yaml.safe_load((MODULE_ROOT / "data" / filename).read_text()) or []


class TestPackIntegrity(L10nBrTestBase):
    async def _pack_taxes(self):
        identifiers = [
            r["identifier"] for r in self._seed_records("taxes.yaml")
            if r.get("data_type") == "Tax"
        ]
        return await self.Tax.filter(identifier__in=identifiers).all()

    async def test_the_chart_of_accounts_is_installed(self):
        identifiers = [
            r["identifier"] for r in self._seed_records("chart_of_accounts.yaml")
            if r.get("data_type") == "Account"
        ]
        self.assertTrue(identifiers, "the pack declares no accounts")
        loaded = await self.Account.filter(identifier__in=identifiers).count()
        self.assertEqual(
            loaded, len(identifiers),
            "some declared chart accounts were not loaded",
        )

    async def test_the_declared_taxes_exist(self):
        for record in self._seed_records("taxes.yaml"):
            if record.get("data_type") != "Tax":
                continue
            identifier = record["identifier"]
            tax = await self.Tax.filter(identifier=identifier).first()
            self.assertIsNotNone(tax, f"tax '{identifier}' is declared but was not loaded")

    async def test_every_fiscal_default_resolves_to_a_real_record(self):
        """The dangling-identifier check. A default that points at nothing is
        silently skipped on adoption, leaving the company untaxed."""
        defaults = self._fiscal_defaults()
        self.assertTrue(defaults, "the pack declares no fiscal defaults")

        for key, identifier in defaults.items():
            if key.endswith("_tax"):
                record = await self.Tax.filter(identifier=identifier).first()
            elif "payment_terms" in key:
                record = await self.PaymentTerm.filter(identifier=identifier).first()
            else:
                continue
            self.assertIsNotNone(
                record, f"fiscal default '{key}' points at missing record '{identifier}'"
            )

    async def test_tax_distributions_point_at_real_accounts(self):
        """A distribution with no account posts tax nowhere — the return will not
        reconcile, and the error surfaces at filing time."""
        for record in self._seed_records("taxes.yaml"):
            if record.get("data_type") != "TaxDistribution":
                continue
            dist = await self.TaxDistribution.filter(identifier=record["identifier"]).first()
            self.assertIsNotNone(dist, f"distribution '{record['identifier']}' was not loaded")
            await dist.fetch_related("account")
            self.assertIsNotNone(
                dist.account, f"distribution '{record['identifier']}' has no account"
            )

    async def test_every_tax_has_a_distribution(self):
        taxes = await self._pack_taxes()
        self.assertTrue(taxes)
        for tax in taxes:
            count = await self.TaxDistribution.filter(tax=tax.id).count()
            self.assertGreater(count, 0, f"tax '{tax.name}' distributes to nothing")

    async def test_distributions_total_one_hundred_percent(self):
        """Anything else silently under- or over-posts the tax liability."""
        for tax in await self._pack_taxes():
            dists = await self.TaxDistribution.filter(tax=tax.id).all()
            total = sum(d.percentage or 0 for d in dists)
            self.assertEqual(total, 100, f"tax '{tax.name}' distributes {total}%, not 100%")

    async def test_sale_and_purchase_taxes_are_scoped_to_their_side(self):
        defaults = self._fiscal_defaults()
        sale = await self.Tax.filter(identifier=defaults["default_sale_tax"]).first()
        purchase = await self.Tax.filter(identifier=defaults["default_purchase_tax"]).first()
        self.assertEqual(sale.applies_on, "Sale")
        self.assertEqual(purchase.applies_on, "Purchase")


class TestAdoption(L10nBrTestBase):
    async def test_adopting_writes_the_companys_default_taxes(self):
        """The end-to-end point of the pack: a company that adopts it starts
        invoicing with the right tax rather than none."""
        Configuration = get_model("Configuration")
        currency = (await get_model("Currency").filter(name="BRL").first()
                    or await get_model("Currency").filter().first())
        company = (await self.Company.create(name="BR Adopter", currency=currency))[0]

        with elevate():
            await Configuration.adopt_localization(self.module, company.id)

        defaults = self._fiscal_defaults()
        expected = await self.Tax.filter(identifier=defaults["default_sale_tax"]).first()
        stored = await self.CompanyConfig.get_value("default_sale_tax", company.id)
        self.assertEqual(stored, expected.id)

    async def test_adopting_writes_the_payment_terms(self):
        Configuration = get_model("Configuration")
        currency = (await get_model("Currency").filter(name="BRL").first()
                    or await get_model("Currency").filter().first())
        company = (await self.Company.create(name="BR Terms Adopter", currency=currency))[0]

        with elevate():
            await Configuration.adopt_localization(self.module, company.id)

        defaults = self._fiscal_defaults()
        expected = await self.PaymentTerm.filter(
            identifier=defaults["default_customer_payment_terms"]
        ).first()
        stored = await self.CompanyConfig.get_value("default_customer_payment_terms", company.id)
        self.assertEqual(stored, expected.id)

    async def test_adopting_twice_is_idempotent(self):
        """Re-selecting the localization in Settings must not duplicate or clear
        anything."""
        Configuration = get_model("Configuration")
        currency = (await get_model("Currency").filter(name="BRL").first()
                    or await get_model("Currency").filter().first())
        company = (await self.Company.create(name="BR Re-Adopter", currency=currency))[0]

        with elevate():
            await Configuration.adopt_localization(self.module, company.id)
            first = await self.CompanyConfig.get_value("default_sale_tax", company.id)
            await Configuration.adopt_localization(self.module, company.id)
            second = await self.CompanyConfig.get_value("default_sale_tax", company.id)

        self.assertEqual(first, second)

    async def test_adoption_without_a_company_is_a_no_op(self):
        Configuration = get_model("Configuration")
        with elevate():
            await Configuration.adopt_localization(self.module, None)


class TestJournalDefaults(L10nBrTestBase):
    async def test_the_install_hook_wired_journal_accounts(self):
        """`post_install` sets each journal's default account. A journal with no
        default account makes posting fail at the first invoice."""
        Journal = get_model("Journal")
        for journal_type in ("Sale", "Purchase"):
            journals = await Journal.filter(type=journal_type).prefetch_related("default_account").all()
            if not journals:
                continue
            self.assertTrue(
                any(j.default_account for j in journals),
                f"no {journal_type} journal received a default account",
            )

    async def test_bank_and_cash_journals_carry_payment_accounts(self):
        Journal = get_model("Journal")
        journals = await Journal.filter(type__in=["Bank", "Cash"]).all()
        if not journals:
            self.skipTest("no bank/cash journal seeded")
        self.assertTrue(
            any(j.payment_debit_account_id and j.payment_credit_account_id for j in journals),
            "no bank/cash journal received payment accounts",
        )
