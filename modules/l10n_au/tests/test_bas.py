# SPDX-License-Identifier: Apache-2.0
"""Australia's BAS GST section filled from what was posted — the lodged labels and the
calculation worksheet, as the ATO's "Completing your BAS for GST" lays them out.

A Sydney company in Australian dollars adopts the pack and trades for a quarter: a taxable
sale, an export, another GST-free sale, an input taxed sale (residential rent); a capital and a
non-capital purchase with GST, a GST-free purchase, a purchase for making input taxed sales, and
imports — GST paid at the border and GST deferred — on their customs value. Checked:

- G1, G10 and G11 INCLUDE GST; every label is in whole dollars, cents dropped;
- G2, G3, G4 sit inside G1; G14 is the purchases without GST, G13 those for input taxed sales;
- 1A and 1B are the GST in the books; the worksheet's G9 and G20 are one-eleventh of G8, G19;
- the deferred import GST is owed at 7A and claimed at 1B, so it nets out of the amount payable.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_au -k test_bas
"""

from datetime import date, timedelta

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class AustraliaBasTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.australia = await Country.filter(code="AUS").first()
        self.usa = await Country.filter(code="USA").first()
        self.aud = await get_model("Currency").filter(name="AUD").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Harbour Supplies Pty Ltd", currency=self.aud.id, country=self.australia.id,
            tax_number="51824753556",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_au").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        self.taxes = {t.identifier: t for t in await get_model("Tax").filter(identifier__startswith="au_").all()}
        product = (await get_model("Product").create(name="Stock item", supply_type="Goods"))[0]
        self.goods = await get_model("ProductVariant").filter(product=product.id).first()
        self.local = (await get_model("Contact").create(
            name="Bondi Traders", country=self.australia.id, is_customer=True, is_vendor=True,
        ))[0]
        self.abroad = (await get_model("Contact").create(
            name="Ohio Inc.", country=self.usa.id, is_customer=True, is_vendor=True,
        ))[0]

    async def _post(self, contact, amount, tax, doc_type="Customer Invoice", customs_value=None):
        FinancialDocument = get_model("FinancialDocument")
        journal_type = "Purchase" if doc_type == "Vendor Bill" else "Sale"
        journal = await get_model("Journal").resolve_default(self.company.id, journal_type)
        line = {"description": "Item", "quantity": 1.0, "unit_price": amount, "product": self.goods.id,
                "taxes": [["set", [self.taxes[tax].id]]]}
        if customs_value is not None:
            line["customs_value"] = customs_value
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type=doc_type, contact=contact.id, company=self.company.id, journal=journal.id,
                currency=self.aud.id, date=date.today(), due_date=date.today() + timedelta(days=30),
            ))[0]
            await document.update(lines=[["create", line]])
            document = await FinancialDocument.filter(id=document.id).first()
            await document.post()
        return document

    async def _labels(self):
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        return {box["code"]: box["value"] for box in (await wizard._get_report_data())["statutory_boxes"]}

    async def test_the_bas_from_the_books(self):
        await self._post(self.local, 1000.50, "au_gst_10")                                     # GST 100.05
        await self._post(self.abroad, 2000.0, "au_gst_export")
        await self._post(self.local, 300.0, "au_gst_free")
        await self._post(self.local, 400.0, "au_gst_input_taxed")
        await self._post(self.local, 5000.0, "au_input_cap", "Vendor Bill")                    # GST 500
        await self._post(self.local, 800.0, "au_input_gst_10", "Vendor Bill")                  # GST 80
        await self._post(self.local, 150.0, "au_input_gst_free", "Vendor Bill")
        await self._post(self.local, 200.0, "au_input_for_input_taxed", "Vendor Bill")         # GST 20, not claimed
        await self._post(self.abroad, 900.0, "au_input_import", "Vendor Bill", customs_value=1000.0)            # 100
        await self._post(self.abroad, 400.0, "au_input_import_deferred", "Vendor Bill", customs_value=500.0)    # 50

        labels = await self._labels()
        expected = {
            "1A": 100.0,                       # 100.05, cents dropped
            "G1": 3800.0,                      # 1,000.50 + 100.05 + 2,000 + 300 + 400 = 3,800.55
            "G2": 2000.0, "G3": 300.0, "G4": 400.0, "G5": 2700.0, "G6": 1100.0, "G8": 1100.0, "G9": 100.0,
            "1B": 730.0,                       # 500 capital + 80 + 100 import + 50 deferred
            "G10": 5500.0,                     # 5,000 + 500
            "G11": 2900.0,                     # 800+80 + 150 + 200+20 + 1,000+100 + 500+50
            "G12": 8400.0, "G13": 220.0, "G14": 150.0, "G16": 370.0, "G17": 8030.0, "G19": 8030.0, "G20": 730.0,
            "7A": 50.0,
            "9": -580.0,                       # 100 + 50 − 730
        }
        self.assertEqual({code: labels[code] for code in expected}, expected)

    async def test_an_existing_database_gets_the_new_labels(self):
        tax = self.taxes["au_gst_10"]
        with elevate():
            await tax.update(base_box=None)
            await get_model("Tax").apply_shipped_boxes("l10n_au")
        tax = await get_model("Tax").filter(id=tax.id).prefetch_related("base_box").first()
        self.assertEqual(tax.base_box.code, "TS")
