# SPDX-License-Identifier: Apache-2.0
"""GSTR-3B filled from what was posted, table by table and tax head by tax head.

A Mumbai company adopts the pack and trades for a month — within Maharashtra, with
Karnataka, abroad — through ordinary invoices and bills, the shipped tax rules choosing the
taxes. Every figure is checked against the return's tables, as GSTN's GSTR-3B utility (V5.8)
lays them out:

- 3.1(a) splits intra-State tax into Central and State/UT tax — from the CGST and SGST
  components of one tax — and keeps inter-State tax as Integrated tax;
- 3.1(b) holds exports under LUT and exports on payment of IGST, with that IGST;
- 3.1(d) holds tax owed under reverse charge, domestic and on imported services, by head;
- 3.1(e) holds non-GST supplies;
- 4(A) claims imported goods (IGST paid at customs on the customs value) in (1), imported
  services in (2), domestic reverse charge in (3) and the rest in (5); 4(B)(1) shows ITC
  taken back, positive; 4(C) nets them;
- 5 holds exempt purchases, inter- and intra-State apart;
- Table 3.2 lists the inter-State sale to an unregistered buyer under its place of supply.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_in -k test_gstr3b
"""

from datetime import date, timedelta

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class Gstr3bTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.india = await Country.filter(code="IND").first()
        self.usa = await Country.filter(code="USA").first()
        CountryState = get_model("CountryState")
        self.maharashtra = await CountryState.filter(code="IN-MH").first()
        self.karnataka = await CountryState.filter(code="IN-KA").first()
        self.inr = await get_model("Currency").filter(name="INR").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Mumbai Traders Pvt Ltd", currency=self.inr.id, country=self.india.id,
            state=self.maharashtra.id, tax_number="27AAACM1234A1Z5",
        ))[0]
        self.module = await get_model("Module").filter(identifier="l10n_in").first()
        with elevate():
            await get_model("Configuration").adopt_localization(self.module, self.company.id)
        Tax = get_model("Tax")
        self.taxes = {t.identifier: t for t in await Tax.filter(identifier__startswith="india_").all()}
        self.goods = await self._variant("Steel rod", "Goods", "7214")
        self.service = await self._variant("Consulting", "Services", "998311")

    async def _variant(self, name, supply, hsn):
        product = (await get_model("Product").create(
            name=name, supply_type=supply, hs_code=hsn,
            sale_taxes=[["link", [self.taxes["india_gst_18"].id]]],
            purchase_taxes=[["link", [self.taxes["india_input_gst_18"].id]]],
        ))[0]
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _contact(self, state=None, gstin=None, country=None):
        return (await get_model("Contact").create(
            name="Party", country=(country or self.india).id, state=state.id if state else None,
            tax_number=gstin, is_customer=True, is_vendor=True,
        ))[0]

    async def _post(self, contact, variant, amount, doc_type="Customer Invoice", tax=None, customs_value=None):
        FinancialDocument = get_model("FinancialDocument")
        journal_type = "Purchase" if doc_type == "Vendor Bill" else "Sale"
        journal = await get_model("Journal").resolve_default(self.company.id, journal_type)
        line = {"description": "Item", "quantity": 1.0, "unit_price": amount, "product": variant.id}
        if tax:
            line["taxes"] = [["set", [self.taxes[tax].id]]]
        if customs_value is not None:
            line["customs_value"] = customs_value
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type=doc_type, contact=contact.id, company=self.company.id, journal=journal.id,
                currency=self.inr.id, date=date.today(), due_date=date.today() + timedelta(days=30),
            ))[0]
            await document.update(lines=[["create", line]])
            document = await FinancialDocument.filter(id=document.id).first()
            await document.post()
        return document

    async def _reverse_itc(self, central, state):
        """Rule 42: take back ITC already claimed — a journal entry crediting the input tax
        accounts under the ITC-reversal tax."""
        Account = get_model("Account")
        accounts = {
            identifier: await get_model("Account").filter(identifier=identifier).first()
            for identifier in ("cgst_input", "sgst_input")
        }
        expense = await Account.filter(type="Expense").first()
        journal = await get_model("Journal").resolve_default(self.company.id, "Miscellaneous")
        reversal = self.taxes["india_itc_reversal_permanent"]
        JournalEntryLine = get_model("JournalEntryLine")
        with as_company(self.company.id):
            entry = (await get_model("JournalEntry").create(
                date=date.today(), journal=journal.id, currency=self.inr.id, state="Draft",
            ))[0]
            await JournalEntryLine.create(entry=entry.id, account=expense.id, debit=central + state, credit=0.0, label="ITC reversed")
            await JournalEntryLine.create(entry=entry.id, account=accounts["cgst_input"].id, debit=0.0, credit=central,
                                          label="CGST reversed", tax=reversal.id)
            await JournalEntryLine.create(entry=entry.id, account=accounts["sgst_input"].id, debit=0.0, credit=state,
                                          label="SGST reversed", tax=reversal.id)
            await entry.post()

    async def _report(self):
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        return await wizard._get_report_data()

    async def test_the_return_is_filled_table_by_table(self):
        mumbai_customer = await self._contact(self.maharashtra, gstin="27AABCU9603R1ZN")
        bangalore_shop = await self._contact(self.karnataka)                       # unregistered
        overseas = await self._contact(country=self.usa)
        mumbai_vendor = await self._contact(self.maharashtra, gstin="27AAFCD5862R1Z5")
        bangalore_vendor = await self._contact(self.karnataka, gstin="29AABCT1332L1ZU")

        await self._post(mumbai_customer, self.goods, 1000.0)                                  # 3.1(a) C+S
        await self._post(bangalore_shop, self.goods, 2000.0)                                   # 3.1(a) I, 3.2
        await self._post(overseas, self.goods, 500.0)                                          # 3.1(b) LUT
        await self._post(overseas, self.goods, 400.0, tax="india_igst_export_wpay_18")         # 3.1(b) + IGST
        await self._post(mumbai_customer, self.goods, 300.0, tax="india_gst_non_gst")          # 3.1(e)
        await self._post(mumbai_customer, self.service, 700.0, tax="india_gst_rcm_supply")     # 3.1(a) value, no tax
        await self._post(mumbai_vendor, self.goods, 600.0, doc_type="Vendor Bill")             # 4(A)(5) C+S
        await self._post(bangalore_vendor, self.goods, 1000.0, doc_type="Vendor Bill")         # 4(A)(5) I
        await self._post(mumbai_vendor, self.service, 200.0, doc_type="Vendor Bill",
                         tax="india_input_rcm_gst_18")                                         # 3.1(d), 4(A)(3)
        await self._post(overseas, self.service, 1000.0, doc_type="Vendor Bill")               # 3.1(d), 4(A)(2)
        await self._post(overseas, self.goods, 1200.0, doc_type="Vendor Bill",
                         customs_value=1500.0)                                                 # 4(A)(1)
        await self._post(mumbai_vendor, self.goods, 250.0, doc_type="Vendor Bill",
                         tax="india_input_exempt_intra")                                       # 5 intra
        await self._reverse_itc(10.0, 10.0)                                                    # 4(B)(1)

        data = await self._report()
        boxes = {box["code"]: box["value"] for box in data["statutory_boxes"]}
        expected = {
            # 3.1(a)'s value includes the 700.00 supplied under reverse charge (GSTR-1 Table 4B,
            # per GSTN's mapping); its tax is the recipient's, in their 3.1(d).
            "31aTV": 3700.0, "31aI": 360.0, "31aC": 90.0, "31aS": 90.0,
            "31bTV": 900.0, "31bI": 72.0,
            "31cTV": 0.0,
            "31dTV": 1200.0, "31dI": 180.0, "31dC": 18.0, "31dS": 18.0,
            "31eTV": 300.0,
            "4A1I": 270.0,                     # 18% of the customs value, not of the bill
            "4A2I": 180.0,
            "4A3I": 0.0, "4A3C": 18.0, "4A3S": 18.0,
            "4A5I": 180.0, "4A5C": 54.0, "4A5S": 54.0,
            "4B1I": 0.0, "4B1C": 10.0, "4B1S": 10.0,
            "4CI": 630.0, "4CC": 62.0, "4CS": 62.0,
            "5EXI": 0.0, "5EXA": 250.0, "5NGI": 0.0, "5NGA": 0.0,
            "NET": 74.0,                       # (360+90+90+72+180+18+18) − (630+62+62)
        }
        self.assertEqual({code: round(boxes.get(code, 0.0), 2) for code in expected}, expected)

        self.assertEqual(
            [(row["place_of_supply"], row["category"], row["taxable_value"], row["igst"])
             for row in data["in_table_3_2"]],
            [("29-Karnataka", "Unregistered Persons", 2000.0, 360.0)],
        )

    async def test_a_return_outside_india_has_no_table_3_2(self):
        other = (await get_model("Company").create(name="Elsewhere Ltd", currency=self.inr.id))[0]
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today(), "company": other.id,
        })
        self.assertIsNone((await wizard._get_report_data())["in_table_3_2"])

    async def test_an_existing_database_gets_the_new_boxes(self):
        """The update hook maps a database's existing taxes and their components to the
        boxes the pack now ships (here: undone by hand, then re-applied)."""
        Distribution = get_model("TaxDistribution")
        sgst = await Distribution.filter(tax=self.taxes["india_gst_18"].id, tax_component="SGST").first()
        rcm = self.taxes["india_input_rcm_gst_18"]
        with elevate():
            await sgst.update(tax_box=None)
            await rcm.update(tax_box=None)
            await get_model("Tax").apply_shipped_boxes("l10n_in")
        sgst = await Distribution.filter(id=sgst.id).prefetch_related("tax_box").first()
        rcm = await get_model("Tax").filter(id=rcm.id).prefetch_related("tax_box").first()
        self.assertEqual((sgst.tax_box.code, rcm.tax_box.code), ("31aS", "4A3C"))

    async def test_an_existing_database_reports_reverse_charge_supplies_in_3_1_a(self):
        """A database whose reverse-charge supply tax reported nowhere gets its 3.1(a) value
        box once, from the update hook."""
        from fullfinity.engine.middleware import set_param
        from fullfinity.modules.l10n_in import _rcm_supplies_in_31a

        tax = self.taxes["india_gst_rcm_supply"]
        with elevate():
            await tax.update(base_box=None)
            await set_param("l10n_in_rcm_supplies_in_31a", "false")
            await _rcm_supplies_in_31a()
        tax = await get_model("Tax").filter(id=tax.id).prefetch_related("base_box").first()
        self.assertEqual(tax.base_box.code, "31aTV")
