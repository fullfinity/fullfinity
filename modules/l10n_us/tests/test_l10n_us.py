# SPDX-License-Identifier: Apache-2.0
"""US localization — the data pack loads, and everything it points at exists.

A localization is data, not logic, and that is exactly why it fails quietly. The
pack declares its defaults in `fiscal_defaults.yaml` by *identifier*; nothing
checks that those identifiers resolve to real records. A typo — or a tax renamed
in a later edit — leaves the reference dangling, and adopting the localization
then writes nothing at all. The company ends up with no default sale tax and no
error anywhere: invoices are simply raised untaxed until someone notices on a
return.

These tests are therefore mostly integrity checks: every identifier the pack
promises is present and adoption actually writes the company's configuration. The
pack ships no sales tax rate at all — there is no national one — and a database that
adopted it while it shipped a flat 7.5% stops charging it.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_us
"""

from pathlib import Path

import yaml

from fullfinity.engine.base import get_model, elevate
from fullfinity.engine.testing import TestCase

MODULE_ROOT = Path(__file__).resolve().parent.parent
MODULE_ID = "l10n_us"


class L10nUsTestBase(TestCase):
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


class TestPackIntegrity(L10nUsTestBase):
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

    async def test_the_pack_ships_no_sales_tax_rate(self):
        """There is no national sales tax. A rate shipped here would be charged on every
        invoice of every US company, right for almost none of them."""
        self.assertEqual(self._seed_records("taxes.yaml"), [])
        defaults = self._fiscal_defaults()
        self.assertNotIn("default_sale_tax", defaults)
        self.assertNotIn("default_purchase_tax", defaults)

    async def test_every_fiscal_default_resolves_to_a_real_record(self):
        """The dangling-identifier check. A default that points at nothing is
        silently skipped on adoption."""
        defaults = self._fiscal_defaults()
        self.assertTrue(defaults, "the pack declares no fiscal defaults")
        for key, identifier in defaults.items():
            if "payment_terms" in key:
                record = await self.PaymentTerm.filter(identifier=identifier).first()
                self.assertIsNotNone(
                    record, f"fiscal default '{key}' points at missing record '{identifier}'"
                )


class TestAdoption(L10nUsTestBase):
    async def _adopter(self, name):
        currency = await get_model("Currency").filter(name="USD").first()
        return (await self.Company.create(name=name, currency=currency))[0]

    async def test_adopting_sets_no_default_tax(self):
        Configuration = get_model("Configuration")
        company = await self._adopter("US Adopter")
        with elevate():
            await Configuration.adopt_localization(self.module, company.id)
        self.assertIsNone(await self.CompanyConfig.get_value("default_sale_tax", company.id))
        self.assertIsNone(await self.CompanyConfig.get_value("default_purchase_tax", company.id))

    async def test_adopting_writes_the_payment_terms(self):
        Configuration = get_model("Configuration")
        company = await self._adopter("US Terms Adopter")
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
        company = await self._adopter("US Re-Adopter")
        with elevate():
            await Configuration.adopt_localization(self.module, company.id)
            first = await self.CompanyConfig.get_value("default_customer_payment_terms", company.id)
            await Configuration.adopt_localization(self.module, company.id)
            second = await self.CompanyConfig.get_value("default_customer_payment_terms", company.id)
        self.assertEqual(first, second)

    async def test_adoption_without_a_company_is_a_no_op(self):
        Configuration = get_model("Configuration")
        with elevate():
            await Configuration.adopt_localization(self.module, None)


class TestFlatTaxWithdrawn(L10nUsTestBase):
    """A database that adopted the pack while it shipped a flat 7.5% stops charging it."""

    async def _shipped(self, identifier, applies_on, rate=7.5):
        return (await self.Tax.create(
            identifier=identifier, name="Sales Tax", rate=rate, applies_on=applies_on,
        ))[0]

    async def test_defaults_and_products_stop_carrying_the_flat_rate(self):
        from fullfinity.engine.middleware import set_param
        from fullfinity.modules.l10n_us import post_update

        sale = await self._shipped("us_sales_tax", "Sale")
        purchase = await self._shipped("us_purchase_tax", "Purchase")
        company = (await self.Company.create(name="US Early Adopter"))[0]
        await self.CompanyConfig.set_value("default_sale_tax", sale.id, company.id)
        await self.CompanyConfig.set_value("default_purchase_tax", purchase.id, company.id)
        product = (await get_model("Product").create(
            name="Widget", sale_taxes=[["link", [sale.id]]], purchase_taxes=[["link", [purchase.id]]],
        ))[0]

        await set_param("l10n_us_no_flat_sales_tax", "false")
        await post_update()

        self.assertIsNone(await self.CompanyConfig.get_value("default_sale_tax", company.id))
        self.assertIsNone(await self.CompanyConfig.get_value("default_purchase_tax", company.id))
        product = await get_model("Product").filter(id=product.id).prefetch_related("sale_taxes", "purchase_taxes").first()
        self.assertEqual(list(product.sale_taxes), [])
        self.assertEqual(list(product.purchase_taxes), [])
        self.assertIsNotNone(await self.Tax.filter(id=sale.id).first(), "the tax stays for documents issued with it")

    async def test_a_rate_someone_changed_is_left_alone(self):
        from fullfinity.engine.middleware import set_param
        from fullfinity.modules.l10n_us import post_update

        sale = await self._shipped("us_sales_tax", "Sale", rate=8.25)
        company = (await self.Company.create(name="US Own Rate"))[0]
        await self.CompanyConfig.set_value("default_sale_tax", sale.id, company.id)

        await set_param("l10n_us_no_flat_sales_tax", "false")
        await post_update()

        self.assertEqual(await self.CompanyConfig.get_value("default_sale_tax", company.id), sale.id)


class TestJournalDefaults(L10nUsTestBase):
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
