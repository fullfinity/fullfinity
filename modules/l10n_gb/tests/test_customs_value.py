# SPDX-License-Identifier: Apache-2.0
"""United Kingdom: import VAT is levied on the customs value, not on the supplier's price.

Import VAT is charged on the goods' value for customs — cost, insurance and freight to the
border plus the duty — as HMRC's import VAT certificate (C79) or postponed VAT statement
states it in sterling. A bill from a foreign supplier is in dollars for the goods alone.

- the import VAT on a dollar bill is worked out on the customs value in GBP, as entered;
- the return reports that value, not the converted bill;
- a database that already had the pack's import taxes gets them levied on the customs value
  (the ledger entry this file is the fixture for).

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_gb -k test_customs_value
"""

from datetime import date, timedelta

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class UkCustomsValueTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        home = await Country.filter(code="GBR").first()
        self.usa = await Country.filter(code="USA").first()
        Currency = get_model("Currency")
        self.local = await Currency.filter(name="GBP").include_archived().first()
        self.usd = await Currency.filter(name="USD").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Sheffield Imports Ltd", currency=self.local.id, country=home.id, tax_number="GB123456789",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_gb").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        self.taxes = {t.identifier: t for t in await get_model("Tax").filter(identifier__startswith="uk_").all()}
        product = (await get_model("Product").create(name="Steel coil", supply_type="Goods"))[0]
        self.goods = await get_model("ProductVariant").filter(product=product.id).first()
        self.supplier = (await get_model("Contact").create(
            name="Ohio Steel Inc.", country=self.usa.id, is_vendor=True,
        ))[0]

    async def test_import_vat_on_a_dollar_bill_is_levied_on_the_customs_value(self):
        FinancialDocument = get_model("FinancialDocument")
        journal = await get_model("Journal").resolve_default(self.company.id, "Purchase")
        with as_company(self.company.id):
            bill = (await FinancialDocument.create(
                type="Vendor Bill", contact=self.supplier.id, company=self.company.id, journal=journal.id,
                currency=self.usd.id, exchange_rate=0.79, date=date.today(),
                due_date=date.today() + timedelta(days=30),
            ))[0]
            await bill.update(lines=[["create", {
                "description": "Steel coil", "quantity": 1.0, "unit_price": 1000.0,
                "product": self.goods.id, "customs_value": 912.4,
                "taxes": [["set", [self.taxes["uk_input_vat_import_border_20"].id]]],
            }]])
            bill = await FinancialDocument.filter(id=bill.id).first()
            await bill.post()

        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        # Box 7 is whole pounds, as HMRC takes it.
        boxes = {box["code"]: box["value"] for box in (await wizard._get_report_data())["statutory_boxes"]}
        self.assertEqual({code: round(boxes.get(code, 0.0), 2) for code in {'4': 182.48, '7': 912.0}}, {'4': 182.48, '7': 912.0})

    async def test_an_existing_database_gets_its_import_taxes_levied_on_the_customs_value(self):
        from fullfinity.modules.l10n_gb.migrations import ship_customs_value

        Tax = get_model("Tax")
        shipped = ['uk_input_vat_pva_20', 'uk_input_vat_import_border_20', 'uk_input_vat_pva_5', 'uk_input_vat_import_border_5']
        with elevate():
            await Tax.filter(identifier__in=shipped).update(levied_on_customs_value=False)
            await ship_customs_value(None)
            flags = {tax.identifier: tax.levied_on_customs_value for tax in await Tax.filter(identifier__in=shipped).all()}
        self.assertEqual(flags, {identifier: True for identifier in shipped})
