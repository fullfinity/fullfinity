# SPDX-License-Identifier: Apache-2.0
"""The EC Sales List: per customer VAT number, goods supplied free of VAT and services
reverse-charged to businesses in OTHER EU countries — read from the posted ledger.

The authorities match it against each customer's own return, so what is left out matters
as much as what is in: a domestic reverse charge and an export are not intra-community
supplies, and a credit note takes its amount back off the customer's line.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_ec_sales_list
"""

from datetime import date, timedelta

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class EcSalesListTest(InvoicingGapsTestBase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        Contact = get_model("Contact")
        Tax = get_model("Tax")
        self.germany = await Country.filter(code="DEU").first()
        await self.company_a.update(country=self.germany.id, tax_number="DE123456789", legal_form="GmbH")

        async def zero_tax(name, category):
            tax = (await Tax.create(name=name, rate=0.0, applies_on="Sale", vat_category=category,
                                    exemption_reason=f"{name} reason"))[0]
            await get_model("TaxDistribution").create(
                tax=tax.id, account=self.tax_payable_account.id,
                refund_account=self.tax_payable_account.id, percentage=100,
            )
            return tax

        self.ic_goods = await zero_tax("0% IC goods", "Intra-Community Supply")
        self.rc_services = await zero_tax("0% RC services", "Reverse Charge")
        self.export = await zero_tax("0% export", "Export (Outside EU)")

        async def customer(name, code, vat):
            country = await Country.filter(code=code).first()
            return (await Contact.create(name=name, country=country.id, tax_number=vat, is_customer=True))[0]

        self.french = await customer("Atelier Lumière", "FRA", "12345678901")
        self.greek = await customer("Elliniki AE", "GRC", "EL094259216")
        self.domestic = await customer("Bau GmbH", "DEU", "DE987654321")
        self.american = await customer("Acme Inc", "USA", "12-3456789")

    async def _post(self, contact, tax, amount, doc_type="Customer Invoice"):
        FinancialDocument = get_model("FinancialDocument")
        document = (await FinancialDocument.create(
            type=doc_type, contact=contact.id, journal=self.sale_journal.id, company=self.company_a.id,
            currency=self.usd.id, date=date.today(), due_date=date.today() + timedelta(days=30),
        ))[0]
        await document.update(lines=[["create", {
            "description": "Supply", "quantity": 1.0, "unit_price": amount,
            "account": self.income_account.id, "taxes": [["link", tax.id]],
        }]])
        document = await FinancialDocument.filter(id=document.id).first()
        await document.post()
        return document

    async def _list(self):
        wizard = await get_model("EcSalesListWizard").new({
            "date_from": date.today() - timedelta(days=1),
            "date_to": date.today() + timedelta(days=1),
            "company": self.company_a.id,
        })
        return await wizard._get_report_data()

    async def test_goods_and_services_are_listed_per_vat_number(self):
        await self._post(self.french, self.ic_goods, 1000.0)
        await self._post(self.french, self.rc_services, 250.0)
        await self._post(self.greek, self.ic_goods, 400.0)
        data = await self._list()
        lines = {(l["vat_number"], l["kind"]): l["amount"] for l in data["lines"]}
        self.assertEqual(lines, {
            ("EL094259216", "Goods"): 400.0,
            ("FR12345678901", "Goods"): 1000.0,
            ("FR12345678901", "Services"): 250.0,
        })
        self.assertAlmostEqual(data["total_goods"], 1400.0, places=2)
        self.assertAlmostEqual(data["total_services"], 250.0, places=2)

    async def test_a_credit_note_reduces_the_customers_line(self):
        await self._post(self.french, self.ic_goods, 1000.0)
        await self._post(self.french, self.ic_goods, 300.0, doc_type="Credit Note")
        data = await self._list()
        self.assertEqual([(l["vat_number"], l["amount"]) for l in data["lines"]], [("FR12345678901", 700.0)])

    async def test_a_domestic_reverse_charge_and_an_export_are_not_listed(self):
        await self._post(self.domestic, self.rc_services, 800.0)
        await self._post(self.american, self.export, 900.0)
        self.assertEqual((await self._list())["lines"], [])

    async def test_a_customer_whose_vat_number_went_missing_is_flagged(self):
        await self._post(self.french, self.ic_goods, 1000.0)
        await self.french.update(tax_number=None)
        data = await self._list()
        self.assertEqual(data["missing_vat_numbers"], ["Atelier Lumière"])

    async def test_vat_numbers_carry_the_member_state_prefix(self):
        Country = get_model("Country")
        france = await Country.filter(code="FRA").first()
        greece = await Country.filter(code="GRC").first()
        self.assertEqual(france.vat_identifier("123 456 789"), "FR123456789")
        self.assertEqual(france.vat_identifier("fr12-345"), "FR12345")
        self.assertEqual(greece.vat_identifier("094259216"), "EL094259216")
        self.assertEqual(greece.vat_prefix(), "EL")
        self.assertEqual(self.germany.vat_identifier(""), "")

    async def test_the_report_renders(self):
        await self._post(self.french, self.ic_goods, 1000.0)
        wizard = await get_model("EcSalesListWizard").new({
            "date_from": date.today() - timedelta(days=1),
            "date_to": date.today() + timedelta(days=1),
            "company": self.company_a.id,
        })
        result = await wizard.action_generate_report()
        self.assertEqual(result["type"], "report")
        # Render it: a template error or a swallowed block would leave the data right and
        # the filed paper wrong.
        from fullfinity.engine.reports import generate_pdf_bytes

        admin = await self.ensure_admin_user()
        await admin.update(default_company=self.company_a.id)
        self.act_as(admin)
        html, _f, _m = await generate_pdf_bytes(
            report_id=result["report_id"], model="EcSalesListWizard",
            report_data=result["report_data"], force_html=True,
        )
        html = html.decode()
        self.assertIn("FR12345678901", html)
        self.assertIn("Atelier Lumière", html)
        self.assertIn("DE123456789", html)
