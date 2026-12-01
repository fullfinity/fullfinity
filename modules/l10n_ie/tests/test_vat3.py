# SPDX-License-Identifier: Apache-2.0
"""Ireland's VAT3 filled from what was posted, box by box — and the trading details of the
annual VAT RTD that the tax codes can tell.

A Dublin company in euro adopts the pack and trades: sales at 23%, 13.5%, 9%, 4.8%, 0% and
exempt; goods to an EU business (intra-Community supply) and services to one (reverse charge);
an export and services to a business outside the EU; a domestic reverse-charge supply.
Purchases at each rate, the flat-rate addition paid to an unregistered farmer, goods acquired
from the EU at 23%, 13.5% and 0%, EU services at 23% and exempt, services from outside the EU,
goods imported under postponed accounting (23% and 0%) and with VAT paid at the border — both
on their customs value — and construction services under the domestic reverse charge.
Checked against Revenue's VAT3 guidance:

- T1 is the VAT on sales plus the VAT self-accounted on acquisitions, reverse-charged services,
  postponed-accounting imports and the domestic reverse charge; T2 the VAT reclaimed on all of
  them, the border import VAT and the flat-rate addition;
- every figure is whole euro, rounded to the nearest euro (a half going up) — ROS takes the
  VAT3 "in Euro only. (No cent)" — and T3/T4 are worked out from the whole-euro T1 and T2;
- T3/T4 are the difference, whichever way it falls — never both;
- E1, ES1 are the values sent to the EU, E2, ES2 received from it, PA1 the customs value;
- the RTD's supplies (section 1) and acquisitions (section 2) by rate, VAT-exclusive;
- a credit note reduces the boxes it touched.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_ie -k test_vat3
"""

from datetime import date, timedelta

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class IrelandVat3Test(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.ireland = await Country.filter(code="IRL").first()
        self.france = await Country.filter(code="FRA").first()
        self.usa = await Country.filter(code="USA").first()
        self.eur = await get_model("Currency").filter(name="EUR").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Liffey Trading Ltd", currency=self.eur.id, country=self.ireland.id,
            tax_number="IE6388047V",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_ie").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        self.taxes = {t.identifier: t for t in await get_model("Tax").filter(identifier__startswith="ie_").all()}
        product = (await get_model("Product").create(name="Stock item", supply_type="Goods"))[0]
        self.goods = await get_model("ProductVariant").filter(product=product.id).first()
        self.local = (await get_model("Contact").create(
            name="Grafton Retail Ltd", country=self.ireland.id, is_customer=True, is_vendor=True,
            tax_number="IE9700053D",
        ))[0]
        self.eu = (await get_model("Contact").create(
            name="Lyon Négoce SARL", country=self.france.id, is_customer=True, is_vendor=True,
            tax_number="FR40303265045",
        ))[0]
        self.abroad = (await get_model("Contact").create(
            name="Ohio Inc.", country=self.usa.id, is_customer=True, is_vendor=True,
        ))[0]

    async def _post(self, contact, amount, tax, doc_type="Customer Invoice", customs_value=None, **vals):
        FinancialDocument = get_model("FinancialDocument")
        journal_type = "Purchase" if doc_type in ("Vendor Bill", "Vendor Credit Note") else "Sale"
        journal = await get_model("Journal").resolve_default(self.company.id, journal_type)
        line = {"description": "Item", "quantity": 1.0, "unit_price": amount, "product": self.goods.id,
                "taxes": [["set", [self.taxes[tax].id]]]}
        if customs_value is not None:
            line["customs_value"] = customs_value
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type=doc_type, contact=contact.id, company=self.company.id, journal=journal.id,
                currency=self.eur.id, date=date.today(), due_date=date.today() + timedelta(days=30), **vals,
            ))[0]
            await document.update(lines=[["create", line]])
            document = await FinancialDocument.filter(id=document.id).first()
            await document.post()
        return document

    async def _boxes(self):
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        return {box["code"]: box["value"] for box in (await wizard._get_report_data())["statutory_boxes"]}

    async def _trade(self):
        # Sales
        await self._post(self.local, 1000.40, "ie_vat_23")                     # VAT 230.09
        await self._post(self.local, 500.0, "ie_vat_13_5")                     # VAT 67.50
        await self._post(self.local, 200.0, "ie_vat_9")                        # VAT 18.00
        await self._post(self.local, 100.0, "ie_vat_4_8")                      # VAT 4.80
        await self._post(self.local, 300.0, "ie_vat_0")
        await self._post(self.local, 150.0, "ie_vat_exempt")
        await self._post(self.eu, 2000.0, "ie_vat_ic_goods")
        await self._post(self.eu, 800.0, "ie_vat_eu_services")
        await self._post(self.abroad, 700.0, "ie_vat_export")
        await self._post(self.abroad, 400.0, "ie_vat_services_outside_eu")
        await self._post(self.local, 600.0, "ie_vat_domestic_rc")
        # Purchases
        bill = "Vendor Bill"
        await self._post(self.local, 1000.0, "ie_input_23", bill)              # 230
        await self._post(self.local, 400.0, "ie_input_13_5", bill)             # 54
        await self._post(self.local, 100.0, "ie_input_9", bill)                # 9
        await self._post(self.local, 50.0, "ie_input_4_8", bill)               # 2.40
        await self._post(self.local, 1000.0, "ie_input_flat_rate_farmer", bill)  # 45
        await self._post(self.eu, 3000.0, "ie_input_ic_goods_23", bill)        # 690 owed and reclaimed
        await self._post(self.eu, 1000.0, "ie_input_ic_goods_13_5", bill)      # 135
        await self._post(self.eu, 500.0, "ie_input_ic_goods_0", bill)
        await self._post(self.eu, 1200.0, "ie_input_eu_services_23", bill)     # 276
        await self._post(self.eu, 300.0, "ie_input_eu_services_exempt", bill)
        await self._post(self.abroad, 900.0, "ie_input_non_eu_services_23", bill)               # 207
        await self._post(self.abroad, 2000.0, "ie_input_pa_23", bill, customs_value=2500.0)     # 575
        await self._post(self.abroad, 100.0, "ie_input_pa_0", bill, customs_value=120.0)
        await self._post(self.abroad, 1000.0, "ie_input_import_23", bill, customs_value=1100.0)  # 253, reclaimed only
        await self._post(self.local, 2000.0, "ie_input_domestic_rc_13_5", bill)                  # 270

    async def test_every_vat3_box_from_the_books(self):
        await self._trade()
        boxes = await self._boxes()
        expected = {
            # 230.09 + 67.50 + 18 + 4.80 = 320.39 on sales;
            # self-accounted 690 + 135 + 276 + 207 + 575 + 270 = 2,153 → 2,473.39
            "T1": 2473.0,
            # 230 + 54 + 9 + 2.40 + 45 = 340.40; + 2,153 self-accounted + 253 at the border → 2,746.40
            "T2": 2746.0,
            "T3": 0.0,
            "T4": 273.0,
            "E1": 2000.0,
            "E2": 4500.0,                      # 3,000 + 1,000 + 500
            "ES1": 800.0,
            "ES2": 1500.0,                     # 1,200 + 300
            "PA1": 2620.0,                     # customs values 2,500 + 120
        }
        self.assertEqual({code: boxes[code] for code in expected}, expected)

    async def test_the_rtd_trading_details_by_rate(self):
        await self._trade()
        boxes = await self._boxes()
        expected = {
            # Section 1 — supplies
            "E3": 150.0, "D4": 3900.0,         # 2,000 + 800 + 700 + 400
            "D1": 300.0, "C5": 100.0, "BC5": 200.0, "AC5": 500.0,
            "P1": 1900.0,                      # 1,000.40 + 900 of services from outside the EU
            "Z1": 7050.0,
            # Section 2 — acquisitions from the EU and postponed-accounting imports
            "E4": 300.0, "D2": 620.0,          # 500 goods + 120 imports at 0%
            "C6": 0.0, "BC6": 0.0, "AC6": 1000.0,
            "P2": 6700.0,                      # 3,000 goods + 1,200 services + 2,500 imports
            "Z2": 8620.0, "PA2": 2620.0,
        }
        self.assertEqual({code: boxes[code] for code in expected}, expected)

    async def test_vat_payable_when_sales_outweigh_purchases(self):
        await self._post(self.local, 10000.0, "ie_vat_23")                    # 2,300
        await self._post(self.local, 2000.0, "ie_input_23", "Vendor Bill")    # 460
        boxes = await self._boxes()
        self.assertEqual((boxes["T1"], boxes["T2"], boxes["T3"], boxes["T4"]), (2300.0, 460.0, 1840.0, 0.0))

    async def test_a_credit_note_reduces_the_boxes_it_touched(self):
        invoice = await self._post(self.eu, 2000.0, "ie_vat_ic_goods")
        await self._post(self.local, 1000.0, "ie_vat_23")
        await self._post(
            self.eu, 500.0, "ie_vat_ic_goods", "Credit Note",
            source_document=invoice.number, credit_reason="Goods returned",
        )
        await self._post(
            self.local, 100.0, "ie_vat_23", "Credit Note",
            source_document="INV/2026/0001", credit_reason="Price reduced",
        )
        boxes = await self._boxes()
        self.assertEqual((boxes["T1"], boxes["E1"], boxes["D4"], boxes["P1"]), (207.0, 1500.0, 1500.0, 900.0))

    async def test_every_figure_is_rounded_to_the_nearest_euro(self):
        """Cents that would be dropped by truncation are rounded instead: every box below lands
        on a different whole euro than dropping the cents would give."""
        await self._post(self.local, 1002.50, "ie_vat_23")                     # VAT 230.58
        await self._post(self.eu, 2000.49, "ie_vat_ic_goods")
        await self._post(self.eu, 800.50, "ie_vat_eu_services")
        await self._post(self.local, 51.0, "ie_input_13_5", "Vendor Bill")     # VAT 6.89
        await self._post(self.eu, 300.75, "ie_input_ic_goods_23", "Vendor Bill")  # 69.17 owed and reclaimed
        await self._post(self.abroad, 100.0, "ie_input_pa_0", "Vendor Bill", customs_value=120.50)
        boxes = await self._boxes()
        expected = {
            "T1": 300.0,                       # 230.58 + 69.17 = 299.75
            "T2": 76.0,                        # 6.89 + 69.17 = 76.06
            "T3": 224.0,                       # the whole-euro T1 less the whole-euro T2
            "T4": 0.0,
            "E1": 2000.0,                      # 2,000.49 — under a half, down
            "ES1": 801.0,                      # 800.50 — a half, up
            "E2": 301.0,                       # 300.75
            "ES2": 0.0,
            "PA1": 121.0,                      # customs value 120.50
            "D4": 2801.0,                      # 2,000.49 + 800.50 = 2,800.99
            "P1": 1003.0,                      # 1,002.50 — the RTD too
            "P2": 301.0,
        }
        self.assertEqual({code: boxes[code] for code in expected}, expected)

    async def test_the_shipped_boxes_round_to_the_nearest_euro(self):
        """Every whole-euro box Ireland ships rounds to the nearest euro — none is left
        dropping the cents, which would under-report up to 99c a box."""
        module = await get_model("Module").filter(identifier="l10n_ie").first()
        boxes = await get_model("TaxReportBox").filter(localization=module.id, whole_units=True).all()
        self.assertGreater(len(boxes), 0)
        self.assertEqual({box.whole_units_rounding for box in boxes}, {"Round to Nearest"})
        vat3 = {box.code for box in boxes}
        self.assertTrue({"T1", "T2", "T3", "T4", "E1", "E2", "ES1", "ES2", "PA1"} <= vat3)
