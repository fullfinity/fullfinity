# SPDX-License-Identifier: Apache-2.0
"""Which customer a tax rule matches: by whether they hold a tax ID, and by the country the
goods are delivered to.

- A consumers-only rule ("Only Without Tax ID") is the counterpart of a business rule: a
  registered business in that country never matches it, whatever the sequence order.
- A document's delivery address decides the country — goods are taxed where they arrive.
  An American buyer's order delivered to a warehouse in the seller's own country is a
  domestic sale, not an export.
- A posted tax line says whether it taxed goods or services, so a return can report them
  apart.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_tax_rule_conditions
"""

from datetime import date, timedelta

from fullfinity.engine.base import ValidationError, get_model
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class TaxRuleConditionsTest(InvoicingGapsTestBase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        TaxRule = get_model("TaxRule")
        # A country with no localization pack: a company moved to a country whose pack is
        # installed adopts that pack's own rules, and these tests are about the rules they make.
        self.home = await Country.filter(code="NLD").first()
        self.usa = await Country.filter(code="USA").first()
        await self.company_a.update(country=self.home.id)
        self.consumer_rule = (await TaxRule.create(
            name="Dutch consumers", company=self.company_a.id, auto_apply=True, sequence=1,
            country=self.home.id, tax_id_absent=True,
        ))[0]
        self.export_rule = (await TaxRule.create(
            name="Exports", company=self.company_a.id, auto_apply=True, sequence=5, country=self.usa.id,
        ))[0]

    async def _contact(self, country, vat=None):
        return (await get_model("Contact").create(
            name="Customer", country=country.id, tax_number=vat, is_customer=True,
        ))[0]

    async def test_a_consumers_only_rule_skips_a_registered_business(self):
        TaxRule = get_model("TaxRule")
        consumer = await self._contact(self.home)
        business = await self._contact(self.home, vat="NL123456789B01")
        self.assertEqual((await TaxRule.get_tax_rule(consumer, self.company_a)).id, self.consumer_rule.id)
        self.assertIsNone(await TaxRule.get_tax_rule(business, self.company_a))

    async def test_a_rule_cannot_both_require_and_exclude_a_tax_id(self):
        with self.assertRaises(ValidationError):
            await self.consumer_rule.update(tax_id_required=True)

    async def test_the_delivery_country_decides(self):
        TaxRule = get_model("TaxRule")
        american = await self._contact(self.usa)
        warehouse = (await get_model("Contact").create(
            name="Rotterdam warehouse", parent=american.id, entity_type="Address", is_shipping=True,
            country=self.home.id,
        ))[0]
        self.assertEqual((await TaxRule.get_tax_rule(american, self.company_a)).id, self.export_rule.id)
        self.assertEqual(
            (await TaxRule.get_tax_rule(american, self.company_a, delivery=warehouse)).id, self.consumer_rule.id,
        )

    async def test_an_invoice_follows_its_delivery_address(self):
        american = await self._contact(self.usa)
        warehouse = (await get_model("Contact").create(
            name="Rotterdam warehouse", parent=american.id, entity_type="Address", is_shipping=True,
            country=self.home.id,
        ))[0]
        document = (await get_model("FinancialDocument").create(
            type="Customer Invoice", contact=american.id, journal=self.sale_journal.id,
            company=self.company_a.id, currency=self.usd.id, date=date.today(),
            due_date=date.today() + timedelta(days=30), delivery_address=warehouse.id,
        ))[0]
        document = await get_model("FinancialDocument").filter(id=document.id).first()
        self.assertEqual(document.tax_rule_id, self.consumer_rule.id)

    async def test_a_posted_tax_line_says_what_it_taxed(self):
        Product = get_model("Product")
        FinancialDocument = get_model("FinancialDocument")
        lines = []
        for name, supply in (("Widget", "Goods"), ("Support", "Services")):
            product = (await Product.create(name=name, supply_type=supply, sale_taxes=[["link", [self.tax_10.id]]]))[0]
            variant = await get_model("ProductVariant").filter(product=product.id).first()
            lines.append(["create", {"description": name, "quantity": 1.0, "unit_price": 100.0, "product": variant.id}])
        lines.append(["create", {
            "description": "Freight", "quantity": 1.0, "unit_price": 10.0,
            "account": self.income_account.id, "taxes": [["link", self.tax_10.id]],
        }])
        customer = await self._contact(self.home, vat="NL123456789B01")
        document = (await FinancialDocument.create(
            type="Customer Invoice", contact=customer.id, journal=self.sale_journal.id,
            company=self.company_a.id, currency=self.usd.id, date=date.today(),
            due_date=date.today() + timedelta(days=30),
        ))[0]
        await document.update(lines=lines)
        document = await FinancialDocument.filter(id=document.id).first()
        await document.post()
        tax_lines = await get_model("JournalEntryLine").filter(entry=document.entry_id, tax__isnull=False).all()
        self.assertEqual(
            sorted((line.supply_type or "", round(line.tax_base, 2)) for line in tax_lines),
            [("", 10.0), ("Goods", 100.0), ("Services", 100.0)],
        )
