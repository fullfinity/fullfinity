# SPDX-License-Identifier: Apache-2.0
"""E-invoicing (IRN) and e-way bills by file.

- A B2B invoice exports as NIC's INV-01 v1.1 document: supply type, seller and buyer with
  their state codes and PIN, each line's HSN, unit, assessable value and Central/State tax,
  and the invoice value. An export goes as EXPWOP to an unregistered buyer in "96".
- A sale to an unregistered buyer is refused: e-invoicing does not cover B2C.
- The portal's signed reply, imported, records the IRN, acknowledgement and signed QR code on
  the invoice it names — matched by the document number inside the signed invoice — and the
  printed invoice then carries them; a reply for no invoice of ours is reported, not guessed.
- The e-way bill file carries the movement asked for (distance, vehicle) and the goods only;
  a distance outside 1–4,000 km is refused; the number the portal issued is recorded.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_in -k test_einvoice_in
"""

import base64
import json

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.reports import generate_pdf_bytes
from fullfinity.modules.l10n_in.tests import test_gstr3b


def _jwt(claims):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return f"{part({'alg': 'RS256'})}.{part(claims)}.signature"


class IndiaEinvoiceTest(test_gstr3b.Gstr3bTest):
    async def setUp(self):
        await super().setUp()
        await self.company.update(street="12 Marine Drive", city="Mumbai", zip="400020")

    async def _addressed(self, state=None, gstin=None, country=None, zip_code="560001"):
        contact = await self._contact(state, gstin=gstin, country=country)
        await contact.update(street="4 MG Road", city="Bengaluru" if state else "Austin", zip=zip_code)
        return contact

    async def _refused(self, awaitable):
        try:
            await awaitable
        except UserError as error:
            return str(error)
        self.fail("it was not refused")

    async def test_a_b2b_invoice_exports_as_an_inv01_document(self):
        buyer = await self._addressed(self.maharashtra, gstin="27AABCU9603R1ZN", zip_code="400001")
        invoice = await self._post(buyer, self.goods, 1000.0)
        payload = (await invoice._in_irn_payload())
        self.assertEqual(payload["Version"], "1.1")
        self.assertEqual(payload["TranDtls"], {"TaxSch": "GST", "SupTyp": "B2B", "RegRev": "N", "IgstOnIntra": "N"})
        self.assertEqual(payload["DocDtls"]["No"], invoice.number)
        self.assertEqual((payload["SellerDtls"]["Gstin"], payload["SellerDtls"]["Pin"], payload["SellerDtls"]["Stcd"]),
                         ("27AAACM1234A1Z5", 400020, "27"))
        self.assertEqual((payload["BuyerDtls"]["Gstin"], payload["BuyerDtls"]["Pos"]), ("27AABCU9603R1ZN", "27"))
        item = payload["ItemList"][0]
        self.assertEqual(
            (item["HsnCd"], item["Unit"], item["AssAmt"], item["GstRt"], item["CgstAmt"], item["SgstAmt"], item["IgstAmt"], item["TotItemVal"]),
            ("7214", "NOS", 1000.0, 18.0, 90.0, 90.0, 0.0, 1180.0),
        )
        self.assertEqual(payload["ValDtls"]["TotInvVal"], 1180.0)

        action = await get_model("FinancialDocument").action_download_irn_json([invoice])
        self.assertEqual(json.loads(base64.b64decode(action["content"]))[0]["DocDtls"]["No"], invoice.number)

    async def test_an_export_goes_to_an_unregistered_buyer_abroad(self):
        buyer = await self._addressed(country=self.usa, zip_code="73301")
        invoice = await self._post(buyer, self.goods, 500.0)
        payload = await invoice._in_irn_payload()
        self.assertEqual(payload["TranDtls"]["SupTyp"], "EXPWOP")
        self.assertEqual(
            (payload["BuyerDtls"]["Gstin"], payload["BuyerDtls"]["Pos"], payload["BuyerDtls"]["Stcd"], payload["BuyerDtls"]["Pin"]),
            ("URP", "96", "96", 999999),
        )

    async def test_a_sale_to_an_unregistered_buyer_is_not_e_invoiced(self):
        invoice = await self._post(await self._addressed(self.karnataka), self.goods, 1000.0)
        self.assertIn("no GSTIN", await self._refused(invoice._in_irn_payload()))

    async def test_the_portals_reply_records_the_irn_and_prints_its_qr(self):
        buyer = await self._addressed(self.maharashtra, gstin="27AABCU9603R1ZN", zip_code="400001")
        invoice = await self._post(buyer, self.goods, 1000.0)
        signed = {"data": json.dumps({
            "DocDtls": {"Typ": "INV", "No": invoice.number, "Dt": invoice.date.strftime("%d/%m/%Y")},
            "SellerDtls": {"Gstin": "27AAACM1234A1Z5"},
        })}
        replies = [
            {"AckNo": 112010000011474, "AckDt": "2026-11-25 10:55:00", "Irn": "a" * 64,
             "SignedInvoice": _jwt(signed), "SignedQRCode": _jwt({"data": "qr"}), "Status": "ACT"},
            {"AckNo": 1, "AckDt": "2026-11-25 10:56:00", "Irn": "b" * 64,
             "SignedInvoice": _jwt({"data": json.dumps({"DocDtls": {"Typ": "INV", "No": "NOT-OURS"},
                                                        "SellerDtls": {"Gstin": "27AAACM1234A1Z5"}})}),
             "SignedQRCode": "x"},
        ]
        upload = "reply.json;application/json;base64," + base64.b64encode(json.dumps(replies).encode()).decode()
        wizard = await get_model("IndiaIrnImportWizard").new({"company": self.company.id, "reply_file": upload})
        result = await wizard.action_import_irn_reply()
        self.assertEqual(result["color"], "orange")
        self.assertIn("NOT-OURS", result["message"])

        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual((invoice.in_irn, invoice.in_irn_ack_no), ("a" * 64, "112010000011474"))
        self.assertTrue(invoice.in_irn_signed_qr)

        admin = await self.ensure_admin_user()
        await admin.update(default_company=self.company.id)
        self.act_as(admin)
        report = await get_model("ReportAction").filter(identifier="financial_document_print").first()
        await report.update(report_type="HTML")
        content, _name, _type = await generate_pdf_bytes(
            report_id=report.id, model="FinancialDocument", instance_ids=[invoice.id],
        )
        html = content.decode()
        for anchor in ("in_irn_row", "in_irn_qr"):
            self.assertIn(f'data-anchor="{anchor}"', html)
        self.assertIn("a" * 64, html)

    async def test_the_e_way_bill_file_and_number(self):
        buyer = await self._addressed(self.karnataka, gstin="29AABCT1332L1ZU")
        invoice = await self._post(buyer, self.goods, 60000.0)
        Wizard = get_model("IndiaEwayBillWizard")
        wizard = await Wizard.new({"document": invoice.id, "distance_km": 0, "transport_mode": "Road", "vehicle_number": "KA 12 AB 1234"})
        self.assertIn("4,000 km", await self._refused(wizard._in_eway_payload()))

        wizard = await Wizard.new({"document": invoice.id, "distance_km": 980, "transport_mode": "Road", "vehicle_number": "KA 12 AB 1234"})
        bill = (await wizard._in_eway_payload())["billLists"][0]
        self.assertEqual(
            (bill["supplyType"], bill["subSupplyType"], bill["docType"], bill["toGstin"], bill["fromStateCode"],
             bill["toStateCode"], bill["transDistance"], bill["vehicleNo"], bill["igstValue"], bill["totInvValue"]),
            ("O", 1, "INV", "29AABCT1332L1ZU", 27, 29, 980, "KA12AB1234", 10800.0, 70800.0),
        )
        self.assertEqual((bill["itemList"][0]["hsnCode"], bill["itemList"][0]["igstRate"]), (7214, 18.0))

        wizard = await Wizard.new({"document": invoice.id, "eway_bill_no": "1810 0000 1234"})
        await wizard.action_record_eway_bill()
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual(invoice.in_eway_bill_no, "181000001234")

    # The GSTR-3B cases are inherited; they need not run again.
    test_the_return_is_filled_table_by_table = None
    test_a_return_outside_india_has_no_table_3_2 = None
    test_an_existing_database_gets_the_new_boxes = None
