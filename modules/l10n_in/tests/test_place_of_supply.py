# SPDX-License-Identifier: Apache-2.0
"""Place of supply decides the GST: CGST + SGST within the state, IGST between states,
zero-rated to a customer abroad — and reverse charge is stated, owed and claimed back.

A Maharashtra company (GST state 27). Against the pack's SHIPPED taxes and rules.

- A registered customer is supplied where its GSTIN says it is registered (Section 10(1)(b)
  IGST Act: goods shipped on its instructions elsewhere are still supplied to it there).
- A consumer is supplied where the goods are delivered.
- An Indian customer whose state is unknown cannot be invoiced: the state decides the tax.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_in -k test_place_of_supply
"""

from datetime import date, timedelta

from fullfinity.engine.base import UserError, as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class PlaceOfSupplyTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.india = await get_model("Country").filter(code="IND").first()
        self.usa = await get_model("Country").filter(code="USA").first()
        CountryState = get_model("CountryState")
        self.maharashtra = await CountryState.filter(code="IN-MH").first()
        self.karnataka = await CountryState.filter(code="IN-KA").first()
        currency = await get_model("Currency").filter(name="INR").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Mumbai Traders Pvt Ltd", currency=currency.id, country=self.india.id,
            state=self.maharashtra.id, tax_number="27AAACM1234A1Z5",
        ))[0]
        self.currency = currency
        module = await get_model("Module").filter(identifier="l10n_in").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        Tax = get_model("Tax")
        self.taxes = {t.identifier: t for t in await Tax.filter(identifier__startswith="india_").all()}
        self.goods = await self._variant("Steel rod", "Goods")
        self.service = await self._variant("Consulting", "Services")

    async def _variant(self, name, supply):
        product = (await get_model("Product").create(
            name=name, supply_type=supply, hs_code="7214",
            sale_taxes=[["link", [self.taxes["india_gst_18"].id]]],
            purchase_taxes=[["link", [self.taxes["india_input_gst_18"].id]]],
        ))[0]
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _contact(self, state=None, gstin=None, country=None, delivery_state=None):
        Contact = get_model("Contact")
        contact = (await Contact.create(
            name="Customer", country=(country or self.india).id, state=state.id if state else None,
            tax_number=gstin, is_customer=True, is_vendor=True,
        ))[0]
        delivery = None
        if delivery_state:
            delivery = (await Contact.create(
                name="Site", parent=contact.id, entity_type="Address", is_shipping=True,
                country=self.india.id, state=delivery_state.id,
            ))[0]
        return contact, delivery

    async def _applied(self, contact, delivery=None, variant=None, side="Sale"):
        TaxRule = get_model("TaxRule")
        with as_company(self.company.id):
            rule = await TaxRule.get_tax_rule(contact, self.company, delivery=delivery)
            taxes = await TaxRule.line_taxes(variant or self.goods, side, rule)
        return [tax.identifier for tax in taxes]

    async def _document(self, contact, variant, doc_type="Customer Invoice", taxes=None):
        FinancialDocument = get_model("FinancialDocument")
        journal_type = "Purchase" if doc_type == "Vendor Bill" else "Sale"
        journal = await get_model("Journal").resolve_default(self.company.id, journal_type)
        line = {"description": "Item", "quantity": 1.0, "unit_price": 1000.0, "product": variant.id}
        if taxes is not None:
            line["taxes"] = [["set", [tax.id for tax in taxes]]]
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type=doc_type, contact=contact.id, company=self.company.id, journal=journal.id,
                currency=self.currency.id, date=date.today(), due_date=date.today() + timedelta(days=30),
            ))[0]
            await document.update(lines=[["create", line]])
        return await FinancialDocument.filter(id=document.id).first()

    async def test_every_state_has_its_gst_code(self):
        states = await get_model("CountryState").filter(country=self.india.id).all()
        self.assertEqual(sorted(s.code for s in states if not s.tax_code), [])
        karnataka = await get_model("CountryState").filter(id=self.karnataka.id).first()
        self.assertEqual((karnataka.tax_code, karnataka.name), ("29", "Karnataka"))

    async def test_within_the_state_charges_cgst_and_sgst(self):
        contact, _ = await self._contact(self.maharashtra)
        self.assertEqual(await self._applied(contact), ["india_gst_18"])

    async def test_between_states_charges_igst(self):
        contact, _ = await self._contact(self.karnataka)
        self.assertEqual(await self._applied(contact), ["india_igst_18"])
        self.assertEqual(await self._applied(contact, side="Purchase"), ["india_input_igst_18"])

    async def test_a_registered_customer_is_supplied_where_its_gstin_is_registered(self):
        # Address in Maharashtra, registered in Karnataka (29…): inter-state.
        contact, _ = await self._contact(self.maharashtra, gstin="29AABCU9603R1ZM")
        self.assertEqual(await self._applied(contact), ["india_igst_18"])
        # Registered in Maharashtra, goods sent to its Karnataka site: still intra-state.
        contact, site = await self._contact(self.maharashtra, gstin="27AABCU9603R1ZN", delivery_state=self.karnataka)
        self.assertEqual(await self._applied(contact, site), ["india_gst_18"])

    async def test_a_consumer_is_supplied_where_the_goods_are_delivered(self):
        contact, site = await self._contact(self.maharashtra, delivery_state=self.karnataka)
        self.assertEqual(await self._applied(contact, site), ["india_igst_18"])

    async def test_exports_are_zero_rated_and_imports_follow_the_law(self):
        foreign, _ = await self._contact(country=self.usa)
        self.assertEqual(await self._applied(foreign), ["india_igst_export_lut"])
        # IGST paid at customs, on the bill line's Customs Value (GSTR-3B 4(A)(1)).
        self.assertEqual(await self._applied(foreign, side="Purchase"), ["india_input_igst_import_goods_18"])
        # Imported services: reverse-charged, claimed apart from a domestic reverse charge (4(A)(2)).
        self.assertEqual(
            await self._applied(foreign, variant=self.service, side="Purchase"),
            ["india_input_igst_import_services_18"],
        )

    async def test_an_indian_customer_with_no_state_cannot_be_invoiced(self):
        contact, _ = await self._contact()
        document = await self._document(contact, self.goods)
        with self.assertRaises(UserError) as caught, as_company(self.company.id):
            await document.post()
        self.assertIn("Place of Supply", str(caught.exception))

    async def test_reverse_charge_is_owed_and_claimed_per_component(self):
        vendor, _ = await self._contact(self.maharashtra, gstin="27AAFCV1234B1Z2")
        document = await self._document(
            vendor, self.service, doc_type="Vendor Bill", taxes=[self.taxes["india_input_rcm_gst_18"]],
        )
        with as_company(self.company.id):
            await document.post()
        document = await get_model("FinancialDocument").filter(id=document.id).first()
        self.assertAlmostEqual(document.total_amount, 1000.0, places=2)   # nothing charged by the vendor
        lines = await get_model("JournalEntryLine").filter(
            entry=document.entry_id, tax__isnull=False,
        ).prefetch_related("account").all()
        booked = sorted((l.account.identifier, round(l.debit, 2), round(l.credit, 2)) for l in lines)
        self.assertEqual(booked, [
            ("cgst_input", 90.0, 0.0), ("cgst_payable", 0.0, 90.0),
            ("sgst_input", 90.0, 0.0), ("sgst_payable", 0.0, 90.0),
        ])
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        boxes = {box["code"]: box["value"] for box in (await wizard._get_report_data())["statutory_boxes"]}
        # Owed in 3.1(d) and claimed in 4(A)(3), each head in its own column.
        self.assertEqual(
            {code: round(boxes[code], 2) for code in ("31dTV", "31dC", "31dS", "4A3C", "4A3S", "NET")},
            {"31dTV": 1000.0, "31dC": 90.0, "31dS": 90.0, "4A3C": 90.0, "4A3S": 90.0, "NET": 0.0},
        )

    async def test_the_invoice_states_place_of_supply_and_reverse_charge(self):
        contact, _ = await self._contact(self.karnataka)
        document = await self._document(contact, self.goods)
        self.assertEqual(document.place_of_supply_id, self.karnataka.id)
        with as_company(self.company.id):
            await document.post()
            data = await document.report_invoice_data()
        self.assertEqual(data["place_of_supply"], "29-Karnataka")
        self.assertEqual(data["reverse_charge_statement"], "No")

        foreign, _ = await self._contact(country=self.usa)
        export = await self._document(foreign, self.goods)
        with as_company(self.company.id):
            await export.post()
            data = await export.report_invoice_data()
        self.assertEqual(data["place_of_supply"], "96-Other Country")

    async def test_gst_two_point_zero_rates_ship(self):
        gst40 = await get_model("Tax").filter(identifier="india_gst_40").prefetch_related("distribution_lines").first()
        self.assertEqual(sorted((d.tax_component, d.percentage) for d in gst40.distribution_lines),
                         [("CGST", 50.0), ("SGST", 50.0)])
