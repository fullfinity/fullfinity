# SPDX-License-Identifier: Apache-2.0
"""Canada: GST/HST by the province a supply is made in, the CRA return and Quebec's QST lines.

A Toronto company adopts the pack and sells into each tax zone — Ontario (HST 13%), Nova Scotia
(HST 14% since 1 April 2025), Quebec (GST + QST), British Columbia (GST + PST), Alberta (GST
only) and abroad (zero-rated) — then buys in Ontario and in Quebec and imports goods. Checked
against the CRA's "Instructions for preparing a GST/HST return" and Revenu Quebec's FP-500 lines:

- the province rules choose the tax, Quebec and British Columbia adding theirs beside the GST;
- goods are taxed where they are delivered, even to a registered buyer with an address elsewhere;
- 101 is every sale before tax in whole dollars (zero-rated included); 103 the GST/HST charged
  (not PST, not QST); 106 the input tax credits, the GST paid at the border on the customs
  value included; 109 = 105 − 108 and 113C positive is owed at 115;
- Q203 the QST charged, Q206 the QST input refunds, Q209 the net.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_ca -k test_gst_hst
"""

from datetime import date, timedelta

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class CanadaGstHstTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.canada = await Country.filter(code="CAN").first()
        self.usa = await Country.filter(code="USA").first()
        States = get_model("CountryState")
        self.states = {code: await States.filter(code=code).first() for code in ("CA-ON", "CA-NS", "CA-QC", "CA-BC", "CA-AB")}
        self.cad = await get_model("Currency").filter(name="CAD").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Maple Leaf Supplies Inc.", currency=self.cad.id, country=self.canada.id,
            state=self.states["CA-ON"].id, tax_number="123456789RT0001",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_ca").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        self.taxes = {t.identifier: t for t in await get_model("Tax").filter(identifier__startswith="ca_").all()}
        product = (await get_model("Product").create(
            name="Hockey stick", supply_type="Goods",
            sale_taxes=[["link", [self.taxes["ca_gst_5"].id]]],
            purchase_taxes=[["link", [self.taxes["ca_input_gst_5"].id]]],
        ))[0]
        self.goods = await get_model("ProductVariant").filter(product=product.id).first()

    async def _contact(self, state=None, country=None, tax_number=None):
        return (await get_model("Contact").create(
            name="Party", country=(country or self.canada).id, state=state.id if state else None,
            tax_number=tax_number, is_customer=True, is_vendor=True,
        ))[0]

    async def _post(self, contact, amount, doc_type="Customer Invoice", tax=None, customs_value=None):
        FinancialDocument = get_model("FinancialDocument")
        journal = await get_model("Journal").resolve_default(
            self.company.id, "Purchase" if doc_type == "Vendor Bill" else "Sale",
        )
        line = {"description": "Item", "quantity": 1.0, "unit_price": amount, "product": self.goods.id}
        if tax:
            line["taxes"] = [["set", [self.taxes[tax].id]]]
        if customs_value is not None:
            line["customs_value"] = customs_value
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type=doc_type, contact=contact.id, company=self.company.id, journal=journal.id,
                currency=self.cad.id, date=date.today(), due_date=date.today() + timedelta(days=30),
            ))[0]
            await document.update(lines=[["create", line]])
            document = await FinancialDocument.filter(id=document.id).prefetch_related("lines", "lines__taxes").first()
            charged = sorted(tax.identifier for tax in document.lines[0].taxes)
            await document.post()
        return charged

    async def test_each_province_is_charged_its_own_tax(self):
        self.assertEqual(await self._post(await self._contact(self.states["CA-ON"]), 1000.0), ["ca_hst_13"])
        self.assertEqual(await self._post(await self._contact(self.states["CA-NS"]), 1000.0), ["ca_hst_14"])
        self.assertEqual(await self._post(await self._contact(self.states["CA-QC"]), 1000.0), ["ca_gst_5", "ca_qst_9975"])
        self.assertEqual(await self._post(await self._contact(self.states["CA-BC"]), 1000.0), ["ca_gst_5", "ca_pst_7"])
        self.assertEqual(await self._post(await self._contact(self.states["CA-AB"]), 1000.0), ["ca_gst_5"])
        self.assertEqual(await self._post(await self._contact(country=self.usa), 500.0), ["ca_gst_zero"])

    async def test_goods_are_taxed_where_they_are_delivered(self):
        """A registered Alberta business taking delivery in Ontario pays Ontario's HST."""
        buyer = await self._contact(self.states["CA-AB"], tax_number="987654321RT0001")
        site = (await get_model("Contact").create(
            name="Toronto warehouse", parent=buyer.id, entity_type="Address", is_shipping=True,
            country=self.canada.id, state=self.states["CA-ON"].id,
        ))[0]
        TaxRule = get_model("TaxRule")
        with as_company(self.company.id):
            rule = await TaxRule.get_tax_rule(buyer, self.company, delivery=site)
            taxes = await TaxRule.line_taxes(self.goods, "Sale", rule)
        self.assertEqual([tax.identifier for tax in taxes], ["ca_hst_13"])

    async def test_the_gst_hst_and_qst_returns(self):
        for code in ("CA-ON", "CA-NS", "CA-QC", "CA-BC", "CA-AB"):
            await self._post(await self._contact(self.states[code]), 1000.0)
        await self._post(await self._contact(country=self.usa), 500.0)
        await self._post(await self._contact(self.states["CA-ON"]), 200.0, "Vendor Bill", tax="ca_input_hst_13")     # ITC 26
        await self._post(await self._contact(self.states["CA-QC"]), 100.0, "Vendor Bill", tax="ca_input_qst_9975")   # ITR 9.98
        await self._post(await self._contact(country=self.usa), 1800.0, "Vendor Bill", customs_value=2000.0)          # GST 100 at the border

        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        lines = {box["code"]: box["value"] for box in (await wizard._get_report_data())["statutory_boxes"]}
        expected = {
            "101": 5500.0,                       # five sales of 1,000 + the 500 export, before tax
            "103": 420.0,                        # 130 + 140 + 50 + 50 + 50 (no PST, no QST)
            "105": 420.0,
            "106": 126.0,                        # 26 + 100 at the border
            "108": 126.0, "109": 294.0, "113A": 294.0, "113C": 294.0, "115": 294.0, "114": 0.0,
            "Q203": 99.75, "Q206": 9.98, "Q209": 89.77, "Q213": 89.77, "Q216": 89.77,
        }
        self.assertEqual({code: round(lines[code], 2) for code in expected}, expected)

    async def test_an_existing_database_gets_the_new_lines(self):
        tax = self.taxes["ca_qst_9975"]
        with elevate():
            await tax.update(tax_box=None)
            await get_model("Tax").apply_shipped_boxes("l10n_ca")
        tax = await get_model("Tax").filter(id=tax.id).prefetch_related("tax_box").first()
        self.assertEqual(tax.tax_box.code, "Q203")
