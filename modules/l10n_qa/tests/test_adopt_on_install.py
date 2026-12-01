# SPDX-License-Identifier: Apache-2.0
"""Qatar: a company here takes up the pack — its chart in riyals, the calendar year, and no
VAT — and invoices without tax, with nothing statutory on its tax return.

The pack ships only `data/` (no `demo/`), so nothing here leans on demo records: every company,
contact and product is made by the test. Installing a module inside a test would rebuild the
registry under every other test, so the install's own call is made directly:
`Company.adopt_installed_modules`, which every install route makes once its modules' hooks have
run. The company is staged as it is in a database where the pack arrived after it: in Qatar,
with no pack adopted.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_qa
"""

import uuid
from datetime import date, timedelta
from unittest import mock

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase

PACK = "l10n_qa"
COUNTRY = "QAT"
CURRENCY = "QAR"
ROUNDING = 0.01  # 1 riyal = 100 dirhams
# The accounts only this country's chart carries, with the code it gives them.
OWN_ACCOUNTS = {"qa_withholding_tax_payable": "2322", "qa_social_sports_payable": "2323", "income_tax_payable": "2321"}


class AdoptOnInstallTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.country = await Country.filter(code=COUNTRY).first()
        self.usa = await Country.filter(code="USA").first()
        self.currency = await get_model("Currency").filter(name=CURRENCY).include_archived().first()
        self.pack = await get_model("Module").filter(identifier=PACK).first()

    async def _company(self, country, currency=None):
        """A company in `country` that the pack has not reached — created blank and given its
        country with the country-change adoption held back, which is the state a company is
        in when its pack is installed after it."""
        Company = get_model("Company")
        vals = {"name": f"Co {uuid.uuid4().hex[:6]}"}
        if currency:
            vals["currency"] = currency.id
        company = (await Company.create(**vals))[0]
        with mock.patch.object(get_model("Configuration"), "adopt_country_localization", mock.AsyncMock()):
            await Company.update([company], country=country.id)
        self.assertIsNone(await self._localization(company))
        return company

    async def _localization(self, company):
        return await get_model("CompanyConfig").get_value("fiscal_localization", company.id)

    async def _adopted(self):
        """A company in this country that has taken up the pack, as an install does it."""
        company = await self._company(self.country, self.currency)
        await get_model("Company").adopt_installed_modules(frozenset({PACK}))
        self.assertEqual(await self._localization(company), self.pack.id)
        return company

    async def test_the_pack_is_taken_up_by_its_countrys_companies(self):
        local, american = await self._company(self.country), await self._company(self.usa)
        await get_model("Company").adopt_installed_modules(frozenset({PACK}))
        self.assertEqual(await self._localization(local), self.pack.id)
        # Never by a company in another country. What the American company DOES hold depends
        # on what else the shared install carries, so only "not this pack" is asserted.
        self.assertNotEqual(await self._localization(american), self.pack.id)

    async def test_finishing_first_run_setup_adopts_the_countrys_pack(self):
        company = await self._company(self.country)
        await get_model("Company").adopt_first_run_setup(company)
        self.assertEqual(await self._localization(company), self.pack.id)

    async def test_the_chart_is_the_companys_own(self):
        company = await self._adopted()
        Account = get_model("Account")
        with elevate(), as_company(company.id):
            for identifier, code in OWN_ACCOUNTS.items():
                account = await Account.filter(identifier=identifier).first()
                self.assertIsNotNone(account, identifier)
                overlay = await get_model("FkAccountCompany").filter(
                    account=account.id, company=company.id
                ).first()
                self.assertIsNotNone(overlay, identifier)
                self.assertEqual(overlay.code, code)
            # The receivable is numbered by this chart too, not left on the base chart's code.
            receivable = await Account.filter(identifier="accounts_receivable").first()
            overlay = await get_model("FkAccountCompany").filter(
                account=receivable.id, company=company.id
            ).first()
            self.assertEqual(overlay.code, "1100")

    async def test_the_currency_and_the_year(self):
        self.assertIsNotNone(self.currency)
        self.assertEqual(self.currency.rounding, ROUNDING)
        company = await self._adopted()
        await company.fetch_related("currency")
        self.assertEqual(company.currency.name, CURRENCY)
        CompanyConfig = get_model("CompanyConfig")
        self.assertEqual(await CompanyConfig.get_value("fiscal_year_end_month", company.id), "December")
        self.assertEqual(int(await CompanyConfig.get_value("fiscal_year_end_day", company.id)), 31)

    async def test_no_tax_is_adopted_or_defaulted(self):
        company = await self._adopted()
        CompanyConfig = get_model("CompanyConfig")
        with elevate(), as_company(company.id):
            self.assertEqual(await get_model("FkTaxCompany").filter(company=company.id).count(), 0)
        self.assertIsNone(await CompanyConfig.get_value("default_sale_tax", company.id))
        self.assertIsNone(await CompanyConfig.get_value("default_purchase_tax", company.id))
        self.assertIsNone(await CompanyConfig.get_value("tax_return_period", company.id))

    async def test_a_customer_invoice_posts_without_tax_and_the_return_is_empty(self):
        company = await self._adopted()
        with as_company(company.id):
            product = (await get_model("Product").create(name="Desk", supply_type="Goods"))[0]
            variant = await get_model("ProductVariant").filter(product=product.id).first()
            customer = (await get_model("Contact").create(
                name="Customer", country=self.country.id, is_customer=True,
            ))[0]
            journal = await get_model("Journal").resolve_default(company.id, "Sale")
            FinancialDocument = get_model("FinancialDocument")
            invoice = (await FinancialDocument.create(
                type="Customer Invoice", contact=customer.id, company=company.id, journal=journal.id,
                currency=self.currency.id, exchange_rate=1.0, date=date.today(),
                due_date=date.today() + timedelta(days=30),
            ))[0]
            await invoice.update(lines=[["create", {
                "description": "Desk", "quantity": 2.0, "unit_price": 12.35, "product": variant.id,
            }]])
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            await invoice.post()
            invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.state, "Posted")
        self.assertEqual(invoice.total_tax, 0.0)
        self.assertEqual(round(invoice.total_amount, 2), 24.7)

        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": company.id,
        })
        data = await wizard._get_report_data()
        self.assertEqual(data["statutory_boxes"], [])
        self.assertIsNone(data["statutory_label"])
        self.assertEqual((data["output_lines"], data["input_lines"]), ([], []))
        self.assertEqual(data["net_tax_payable"], 0)

    async def test_the_invoice_names_the_commercial_registration(self):
        regime = await get_model("InvoiceRegime").filter(country=self.country.id).first()
        self.assertEqual(regime.registry_label, "CR No.")
        # No VAT, so nothing about tax is required of the invoice.
        self.assertFalse(regime.require_seller_tax_id)
        self.assertFalse(regime.invoice_title)
        self.assertEqual(regime.company_currency_amounts, "Not Stated")
