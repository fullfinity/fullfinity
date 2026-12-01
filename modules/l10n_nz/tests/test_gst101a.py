# SPDX-License-Identifier: Apache-2.0
"""New Zealand's GST return, GST101A, filled from what was posted — Boxes 5 to 15 as Inland
Revenue's form and its GST guide (IR375) lay them out.

An Auckland company in New Zealand dollars adopts the pack and trades for a period: a
standard-rated sale, exported goods, services to a non-resident, zero-rated land, a going
concern, an exempt supply (residential rent) and a debit adjustment; a purchase with GST, a
purchase without GST, a purchase for making exempt supplies, imported goods with GST paid to
Customs on their customs value, and a credit adjustment. Checked:

- Box 5 INCLUDES GST and the zero-rated supplies, which Box 6 repeats; exempt supplies are in
  neither (they are "not included in your GST return");
- Boxes 8 and 12 are three twenty-thirds of Boxes 7 and 11, to the cent;
- Box 11 holds only the purchases whose GST is claimed — not imported goods, not purchases
  without GST, not those for exempt supplies;
- GST paid to Customs is a credit adjustment in Box 13, with the debit adjustment in Box 9;
- Box 15 is Box 10 minus Box 14, a refund when negative.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_nz -k test_gst101a
"""

from datetime import date, timedelta

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class NewZealandGstReturnTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.new_zealand = await Country.filter(code="NZL").first()
        self.usa = await Country.filter(code="USA").first()
        self.nzd = await get_model("Currency").filter(name="NZD").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Waitematā Supplies Limited", currency=self.nzd.id, country=self.new_zealand.id,
            tax_number="123-456-789",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_nz").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        self.taxes = {t.identifier: t for t in await get_model("Tax").filter(identifier__startswith="nz_").all()}
        product = (await get_model("Product").create(name="Stock item", supply_type="Goods"))[0]
        self.goods = await get_model("ProductVariant").filter(product=product.id).first()
        self.local = (await get_model("Contact").create(
            name="Ponsonby Traders", country=self.new_zealand.id, is_customer=True, is_vendor=True,
        ))[0]
        self.abroad = (await get_model("Contact").create(
            name="Ohio Inc.", country=self.usa.id, is_customer=True, is_vendor=True,
        ))[0]

    async def _post(self, contact, amount, tax, doc_type="Customer Invoice", customs_value=None, source=None):
        FinancialDocument = get_model("FinancialDocument")
        journal_type = "Purchase" if doc_type == "Vendor Bill" else "Sale"
        journal = await get_model("Journal").resolve_default(self.company.id, journal_type)
        line = {"description": "Item", "quantity": 1.0, "unit_price": amount, "product": self.goods.id,
                "taxes": [["set", [self.taxes[tax].id]]]}
        if customs_value is not None:
            line["customs_value"] = customs_value
        values = dict(
            type=doc_type, contact=contact.id, company=self.company.id, journal=journal.id,
            currency=self.nzd.id, date=date.today(), due_date=date.today() + timedelta(days=30),
        )
        if source:
            values["source_document"] = source
        with as_company(self.company.id):
            document = (await FinancialDocument.create(**values))[0]
            await document.update(lines=[["create", line]])
            document = await FinancialDocument.filter(id=document.id).first()
            await document.post()
        return await FinancialDocument.filter(id=document.id).first()

    async def _boxes(self):
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        return {box["code"]: box["value"] for box in (await wizard._get_report_data())["statutory_boxes"]}

    async def test_the_gst_return_from_the_books(self):
        await self._post(self.local, 1000.40, "nz_gst_15")                                    # GST 150.06
        await self._post(self.abroad, 2000.0, "nz_gst_zero_export")
        await self._post(self.abroad, 700.0, "nz_gst_zero_services")
        await self._post(self.local, 5000.0, "nz_gst_zero_land")
        await self._post(self.local, 3000.0, "nz_gst_zero_going_concern")
        await self._post(self.local, 400.0, "nz_gst_exempt")
        await self._post(self.local, 100.0, "nz_gst_debit_adjustment")                        # 15
        await self._post(self.local, 800.0, "nz_input_gst_15", "Vendor Bill")                 # GST 120
        await self._post(self.local, 300.0, "nz_input_no_gst", "Vendor Bill")
        await self._post(self.local, 200.0, "nz_input_exempt_use", "Vendor Bill")             # GST 30, not claimed
        await self._post(self.abroad, 900.0, "nz_input_import", "Vendor Bill", customs_value=1000.0)  # 150 to Customs
        await self._post(self.local, 60.0, "nz_input_credit_adjustment", "Vendor Bill")       # 9

        boxes = await self._boxes()
        expected = {
            "TS": 1000.40, "SG": 150.06,
            "5": 11850.46,                     # 1,000.40 + 150.06 + 2,000 + 700 + 5,000 + 3,000
            "6": 10700.0,
            "7": 1150.46,
            "8": 150.06,                       # 1,150.46 × 3 / 23
            "9": 15.0,
            "10": 165.06,
            "EX": 400.0,
            "PT": 800.0, "PG": 120.0, "NG": 300.0, "XP": 200.0, "XG": 30.0, "IMV": 1000.0,
            "11": 920.0,                       # 800 + 120: no import, no purchase without GST, none for exempt use
            "12": 120.0,
            "13C": 150.0,
            "13": 159.0,                       # 150 Customs GST + 9 credit adjustment
            "14": 279.0,
            "15": -113.94,                     # a refund
        }
        self.assertEqual({code: boxes[code] for code in expected}, expected)

    async def test_three_twenty_thirds_rounds_to_the_cent(self):
        """Box 8 is three twenty-thirds of Box 7, worked from the GST-inclusive figure and rounded
        to the cent."""
        await self._post(self.local, 869.57, "nz_gst_15")                                    # 869.57 + 130.44
        boxes = await self._boxes()
        self.assertEqual((boxes["5"], boxes["7"], boxes["8"], boxes["SG"]), (1000.01, 1000.01, 130.44, 130.44))

    async def test_a_credit_note_reduces_the_period_it_is_issued_in(self):
        """Supply correction information is returned in the period it is provided in (IR375
        p.18): a credit note for part of a sale lowers Box 5 and the GST collected."""
        await self._post(self.local, 1000.0, "nz_gst_15")
        await self._post(self.local, 200.0, "nz_gst_15", "Credit Note", source="INV/2026/0001")
        boxes = await self._boxes()
        self.assertEqual((boxes["5"], boxes["8"], boxes["15"]), (920.0, 120.0, 120.0))

    async def test_imported_goods_owe_customs_not_the_supplier(self):
        """The GST on imported goods is booked as owed to Customs on the customs value, not added
        to the foreign supplier's bill."""
        bill = await self._post(self.abroad, 900.0, "nz_input_import", "Vendor Bill", customs_value=1000.0)
        lines = await get_model("JournalEntryLine").filter(
            entry=bill.entry_id, tax__isnull=False,
        ).prefetch_related("account").all()
        self.assertEqual(
            sorted(
                (l.account.identifier, round(l.debit, 2), round(l.credit, 2), round(l.tax_base, 2))
                for l in lines
            ),
            [("gst_import_clearing", 0.0, 150.0, 1000.0), ("gst_receivable", 150.0, 0.0, 1000.0)],
        )
        self.assertEqual(round(bill.total_amount, 2), 900.0)
