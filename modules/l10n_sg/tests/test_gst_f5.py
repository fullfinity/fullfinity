# SPDX-License-Identifier: Apache-2.0
"""Singapore GST F5 filled from what was posted, box by box, by IRAS's own tax codes — and
partial exemption.

A Singapore company adopts the pack and trades: standard-rated, zero-rated and exempt
(regulation 33 and non-regulation 33) supplies; standard-rated purchases; an imported service
under reverse charge (TXRC-TS); goods imported with GST paid to Customs (IM) and under the
Import GST Deferment Scheme (IGDS), both on their customs value; goods imported under the
Major Exporter Scheme (ME); a residual purchase (TX-RE), one for non-regulation 33 exempt
supplies (TX-N33) and a disallowed expense (BL). Every box is checked against IRAS's box map
(ASR+ guide, Appendix 2):

- 1 includes the reverse-charged service, also reported in 14; 5 includes the imports at
  customs value, the ME import (also in 9) and the IGDS import (also in 21);
- 6 includes the reverse charge; 7 the claimable input tax, import GST and the IGDS claim;
  19 the deferred import GST payable; 8 = 6 − 7, 18 = 8, 20 = 18 + 19; BL is nowhere;
- partial exemption: de minimis fails, the regulation 35 test passes, so input tax for
  non-regulation 33 exempt supplies is booked out in full and residual input tax by the
  recovery ratio rounded to a whole percent; running it again books nothing; a regulation 34
  business also loses its regulation 33 input tax; a business within de minimis loses none.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_sg -k test_gst_f5
"""

from datetime import date, timedelta

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class SingaporeGstF5Test(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.singapore = await Country.filter(code="SGP").first()
        self.usa = await Country.filter(code="USA").first()
        self.sgd = await get_model("Currency").filter(name="SGD").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Lion City Trading Pte Ltd", currency=self.sgd.id, country=self.singapore.id,
            tax_number="M90012345X",
        ))[0]
        self.module = await get_model("Module").filter(identifier="l10n_sg").first()
        with elevate():
            await get_model("Configuration").adopt_localization(self.module, self.company.id)
        self.taxes = {t.identifier: t for t in await get_model("Tax").filter(identifier__startswith="sg_").all()}
        product = (await get_model("Product").create(name="Widget", supply_type="Goods"))[0]
        self.goods = await get_model("ProductVariant").filter(product=product.id).first()
        self.local = (await get_model("Contact").create(
            name="Orchard Pte Ltd", country=self.singapore.id, is_customer=True, is_vendor=True,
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
                currency=self.sgd.id, date=date.today(), due_date=date.today() + timedelta(days=30),
            ))[0]
            await document.update(lines=[["create", line]])
            document = await FinancialDocument.filter(id=document.id).first()
            await document.post()
        return document

    def _dates(self):
        return {"date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
                "company": self.company.id}

    async def _boxes(self):
        wizard = await get_model("TaxReturnWizard").new(self._dates())
        return {box["code"]: box for box in (await wizard._get_report_data())["statutory_boxes"]}

    async def _apportion(self):
        wizard = await get_model("SgInputTaxApportionmentWizard").new(self._dates())
        return await wizard._sg_apportionment()

    async def _trade(self):
        await self._post(self.local, 10000.0, "sg_gst_9")                                     # SR
        await self._post(self.abroad, 2000.0, "sg_gst_0")                                     # ZR
        await self._post(self.local, 1000.0, "sg_gst_exempt")                                 # ES33
        await self._post(self.local, 300.0, "sg_gst_exempt_n33")                              # ESN33
        await self._post(self.local, 5000.0, "sg_input_gst_9", "Vendor Bill")                 # TX
        await self._post(self.abroad, 1000.0, "sg_input_txrc_ts", "Vendor Bill")              # TXRC-TS
        await self._post(self.abroad, 2500.0, "sg_input_im", "Vendor Bill", customs_value=3000.0)    # IM
        await self._post(self.abroad, 1800.0, "sg_input_igds", "Vendor Bill", customs_value=2000.0)  # IGDS
        await self._post(self.abroad, 400.0, "sg_input_me", "Vendor Bill")                    # ME
        await self._post(self.local, 1000.0, "sg_input_tx_re", "Vendor Bill")                 # TX-RE
        await self._post(self.local, 200.0, "sg_input_tx_n33", "Vendor Bill")                 # TX-N33
        await self._post(self.local, 100.0, "sg_input_bl", "Vendor Bill")                     # BL

    async def test_every_box_from_the_iras_codes(self):
        await self._trade()
        boxes = await self._boxes()
        expected = {
            "1": 11000.0, "14": 1000.0, "15": 0.0, "16": 0.0, "17": 0.0,
            "2": 2000.0, "3": 1300.0, "4": 14300.0,
            "5": 12600.0, "9": 400.0, "21": 2000.0,          # 5000+1000+3000+2000+400+1000+200
            "6": 990.0,                                        # 900 + 90 reverse charge
            "7": 1098.0,                                       # 450+90+270+180+90+18
            "8": -108.0, "18": -108.0, "19": 180.0, "20": 72.0,
        }
        self.assertEqual({code: round(boxes[code]["value"], 2) for code in expected}, expected)
        self.assertEqual(boxes["14"]["answer"], "Yes")
        self.assertEqual(boxes["10"]["answer"], "No")

    async def test_partial_exemption_books_out_what_may_not_be_claimed(self):
        await self._trade()
        # Exempt 1,300 of 13,300 total supplies (the reverse-charged service is left out):
        # 9.8% > 5%, so de minimis fails; non-reg 33 300 <= 5% passes regulation 35; the
        # recovery ratio is (12,000 + 1,000) / 13,300 = 97.7% -> 98%.
        result = await self._apportion()
        self.assertEqual((result["de_minimis"], result["ratio"]), (False, 98))
        self.assertAlmostEqual(result["posted"], 19.8, places=2)       # TX-N33 18 + 2% of TX-RE 90
        boxes = await self._boxes()
        self.assertEqual(round(boxes["7"]["value"], 2), 1078.2)
        self.assertEqual(round(boxes["5"]["value"], 2), 12600.0)       # values are untouched

        again = await self._apportion()
        self.assertEqual(again["posted"], 0.0)

    async def test_a_regulation_34_business_loses_its_regulation_33_input_tax_too(self):
        await self._trade()
        await self._post(self.local, 500.0, "sg_input_tx_ess", "Vendor Bill")                 # TX-ESS 45
        with elevate():
            await get_model("CompanyConfig").set_value(
                "sg_partial_exemption_business", "Regulation 34 Business", self.company.id,
            )
        result = await self._apportion()
        # Ratio without regulation 33 exempt supplies: 12,000 / 13,300 = 90.2% -> 90%.
        self.assertEqual(result["ratio"], 90)
        self.assertAlmostEqual(result["posted"], 45.0 + 18.0 + 9.0, places=2)

    async def test_within_de_minimis_everything_is_claimed(self):
        await self._post(self.local, 10000.0, "sg_gst_9")
        await self._post(self.local, 100.0, "sg_gst_exempt")
        await self._post(self.local, 1000.0, "sg_input_tx_re", "Vendor Bill")
        result = await self._apportion()
        self.assertEqual((result["de_minimis"], result["ratio"], result["posted"]), (True, 100, 0.0))

    async def test_an_existing_database_gets_the_boxes_and_classes(self):
        """The update hook: a database seeded before the full F5 gets each tax's boxes and
        partial exemption class from the pack's file."""
        from fullfinity.modules.l10n_sg import _ship_partial_exemption_classes

        tax = self.taxes["sg_input_txrc_ts"]
        with elevate():
            await tax.update(sg_partial_exemption_class=None, self_assessed_base_box=None)
            await get_model("Tax").apply_shipped_boxes("l10n_sg")
            await _ship_partial_exemption_classes()
        tax = await get_model("Tax").filter(id=tax.id).prefetch_related("self_assessed_base_box").first()
        self.assertEqual((tax.sg_partial_exemption_class, tax.self_assessed_base_box.code), ("Taxable Purchase", "14"))
