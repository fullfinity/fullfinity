# SPDX-License-Identifier: Apache-2.0
"""GSTR-1 as the file the GST portal uploads, from what was posted.

A Mumbai company's month: sales to a registered buyer in Maharashtra, to an SEZ unit in
Karnataka, to unregistered buyers at home and in Karnataka (one large enough to be listed on
its own), an export under LUT, an exempt sale, and a credit note. Each lands in the section
GSTN's GSTR-1 schema (Save GSTR-1 v5.0) puts it in, with the shapes it requires:

- B2B per buyer GSTIN, intra-State as Central + State tax, an SEZ supply on payment as SEWP;
- B2CL for the inter-State sale above ₹1 lakh to an unregistered buyer, one by one;
- B2CS summed by supply type, place of supply and rate — the small sales;
- CDNR for the credit note to the registered buyer, positive, with its own number and date;
- EXP for the export without payment (WOPAY), at rate 0;
- NIL for the exempt sale, intra-State B2B;
- HSN, B2B and B2C apart, with the unit's UQC; DOC_ISSUE with the invoice series.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_in -k test_gstr1
"""

import base64
import json
from datetime import date, timedelta

from fullfinity.engine.base import UserError, as_company, get_model
from fullfinity.modules.l10n_in.tests import test_gstr3b


class Gstr1Test(test_gstr3b.Gstr3bTest):
    async def _gstr1(self):
        wizard = await get_model("IndiaGstr1Wizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        return wizard, await wizard.gstr1_payload()

    async def test_the_return_defaults_to_the_previous_month_of_the_company_day(self):
        """The default period is the month before the company's today, not the server's: forty
        days on the company's clock is always another month, which the server's date would
        not follow."""
        from fullfinity.engine.base import company_today

        with as_company(self.company.id), self.move_clock(days=40):
            wizard = await get_model("IndiaGstr1Wizard").new({"company": self.company.id})
            today = await company_today(self.company.id)
        previous_end = today.replace(day=1) - timedelta(days=1)
        self.assertEqual((wizard.date_from, wizard.date_to), (previous_end.replace(day=1), previous_end))
        self.assertGreaterEqual(wizard.date_to, date.today().replace(day=1))

    async def _credit_note(self, contact, variant, amount, source):
        FinancialDocument = get_model("FinancialDocument")
        journal = await get_model("Journal").resolve_default(self.company.id, "Sale")
        with as_company(self.company.id):
            note = (await FinancialDocument.create(
                type="Credit Note", contact=contact.id, company=self.company.id, journal=journal.id,
                currency=self.inr.id, date=date.today(), due_date=date.today(), source_document=source,
                credit_reason="Two rods returned",
            ))[0]
            await note.update(lines=[["create", {
                "description": "Return", "quantity": 1.0, "unit_price": amount, "product": variant.id,
            }]])
            note = await FinancialDocument.filter(id=note.id).first()
            await note.post()
        return note

    async def test_each_supply_lands_in_its_section(self):
        mumbai_customer = await self._contact(self.maharashtra, gstin="27AABCU9603R1ZN")
        sez_unit = await self._contact(self.karnataka, gstin="29AAACS4528G1ZK")
        await sez_unit.update(gst_treatment="SEZ Unit or Developer")
        bangalore_shop = await self._contact(self.karnataka)
        mumbai_consumer = await self._contact(self.maharashtra)
        overseas = await self._contact(country=self.usa)

        sale = await self._post(mumbai_customer, self.goods, 1000.0)
        await self._post(sez_unit, self.goods, 2000.0)
        await self._post(bangalore_shop, self.goods, 150000.0)
        await self._post(bangalore_shop, self.goods, 2000.0)
        await self._post(mumbai_consumer, self.goods, 500.0)
        await self._post(overseas, self.goods, 500.0)
        await self._post(mumbai_customer, self.goods, 300.0, tax="india_gst_exempt")
        await self._credit_note(mumbai_customer, self.goods, 100.0, sale.number)

        _wizard, payload = await self._gstr1()
        self.assertEqual(payload["gstin"], "27AAACM1234A1Z5")
        self.assertEqual(payload["fp"], (date.today() + timedelta(days=1)).strftime("%m%Y"))

        b2b = {entry["ctin"]: entry["inv"] for entry in payload["b2b"]}
        self.assertEqual(sorted(b2b), ["27AABCU9603R1ZN", "29AAACS4528G1ZK"])
        local = b2b["27AABCU9603R1ZN"][0]
        self.assertEqual(
            (local["inum"], local["val"], local["pos"], local["rchrg"], local["inv_typ"]),
            (sale.number, 1180.0, "27", "N", "R"),
        )
        self.assertEqual(local["itms"], [{"num": 1, "itm_det": {"rt": 18.0, "txval": 1000.0, "camt": 90.0, "samt": 90.0, "csamt": 0}}])
        sez = b2b["29AAACS4528G1ZK"][0]
        self.assertEqual((sez["inv_typ"], sez["pos"], sez["itms"][0]["itm_det"]["iamt"]), ("SEWP", "29", 360.0))

        self.assertEqual([(e["pos"], e["inv"][0]["val"]) for e in payload["b2cl"]], [("29", 177000.0)])
        b2cs = {(e["sply_ty"], e["pos"], e["rt"]): e for e in payload["b2cs"]}
        self.assertEqual(
            {k: (v["txval"], v["iamt"], v["camt"], v["samt"]) for k, v in b2cs.items()},
            {("INTER", "29", 18.0): (2000.0, 360.0, 0.0, 0.0), ("INTRA", "27", 18.0): (500.0, 0.0, 45.0, 45.0)},
        )

        note = payload["cdnr"][0]["nt"][0]
        self.assertEqual((payload["cdnr"][0]["ctin"], note["ntty"], note["val"]), ("27AABCU9603R1ZN", "C", 118.0))
        self.assertEqual(note["itms"][0]["itm_det"], {"rt": 18.0, "txval": 100.0, "camt": 9.0, "samt": 9.0, "csamt": 0})

        self.assertEqual([e["exp_typ"] for e in payload["exp"]], ["WOPAY"])
        self.assertEqual(payload["exp"][0]["inv"][0]["itms"], [{"rt": 0.0, "txval": 500.0, "iamt": 0.0, "csamt": 0}])

        self.assertEqual(payload["nil"]["inv"], [{"sply_ty": "INTRAB2B", "nil_amt": 0.0, "expt_amt": 300.0, "ngsup_amt": 0.0}])

        b2b_hsn = payload["hsn"]["hsn_b2b"]
        taxed = next(row for row in b2b_hsn if row["rt"] == 18.0)
        # 1,000 + the SEZ unit's 2,000 − the 100 credited; one rod back.
        self.assertEqual(
            (taxed["hsn_sc"], taxed["uqc"], taxed["qty"], taxed["txval"], taxed["iamt"], taxed["camt"]),
            ("7214", "NOS", 1.0, 2900.0, 360.0, 81.0),
        )
        self.assertTrue(payload["hsn"]["hsn_b2c"])

        issued = {entry["doc_num"]: entry["docs"][0] for entry in payload["doc_issue"]["doc_det_new"]}
        self.assertEqual((issued["1"]["totnum"], issued["1"]["cancel"]), (7, 0))
        self.assertEqual(issued["5"]["totnum"], 1)

    async def test_the_file_downloads_as_json(self):
        await self._post(await self._contact(self.maharashtra, gstin="27AABCU9603R1ZN"), self.goods, 1000.0)
        wizard, _payload = await self._gstr1()
        action = await wizard.action_download_gstr1()
        self.assertEqual(action["type"], "file_download")
        self.assertTrue(action["filename"].startswith("GSTR1_27AAACM1234A1Z5_"))
        self.assertIn("b2b", json.loads(base64.b64decode(action["content"])))

    async def test_a_product_without_hsn_stops_the_file(self):
        product = (await get_model("Product").create(name="Unclassified", supply_type="Goods",
            sale_taxes=[["link", [self.taxes["india_gst_18"].id]]]))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        # Posting refuses it (the regime requires HSN), so the line is given one, posted, then
        # the code taken off the product, as a later edit could.
        await product.update(hs_code="7214")
        await self._post(await self._contact(self.maharashtra, gstin="27AABCU9603R1ZN"), variant, 100.0)
        await product.update(hs_code=None)
        try:
            await self._gstr1()
        except UserError as error:
            self.assertIn("Unclassified", str(error))
        else:
            self.fail("GSTR-1 was prepared with a product that has no HSN code")

    # The GSTR-3B cases are inherited; they need not run again.
    test_the_return_is_filled_table_by_table = None
    test_a_return_outside_india_has_no_table_3_2 = None
    test_an_existing_database_gets_the_new_boxes = None
