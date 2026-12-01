# SPDX-License-Identifier: Apache-2.0
"""UAE: the shipped taxes and rules fill the FTA's VAT201 return, and credit notes state what
they correct.

A Dubai company with an Abu Dhabi branch adopts the pack, sells at home, from the branch and
abroad, and buys at home and abroad. Every box we compute is checked against what was posted
(FTA VAT Returns User Guide; Executive Regulation Arts. 48, 59, 60, 72):

- a supply is reported in the emirate of the establishment that made it (Boxes 1a-1g);
- an export is zero-rated (Box 4) by the shipped rule;
- imported goods are accounted for in the return (Box 6), imported services and domestic
  reverse-charge purchases in Box 3 — and all three recovered in Box 10;
- Box 14 is Box 12 (due) less Box 13 (recoverable).

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_ae
"""

import uuid
from datetime import date, timedelta

from fullfinity.engine.base import UserError, as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class TestAeVat201Data(TestCase):
    async def test_boxes_loaded(self):
        ae = await get_model("Module").filter(identifier="l10n_ae").first()
        boxes = await get_model("TaxReportBox").filter(localization=ae.id).all()
        emirates = [f"1{letter}{v}" for letter in "abcdefg" for v in ("", "V")]
        self.assertEqual(
            sorted(b.code for b in boxes),
            sorted(["1", "1V", *emirates, "3", "3V", "4", "5", "6", "6V", "8", "8V", "9", "9V",
                    "10", "10V", "11", "11V", "12", "13", "14"]),
        )
        regions = {b.code: b.region_code for b in boxes if b.parent_id}
        self.assertEqual((regions["1b"], regions["1bV"], regions["1g"]), ("AE-DU", "AE-DU", "AE-FU"))

    async def test_emirates_carry_the_ftas_names(self):
        names = {s.code: s.name for s in await get_model("CountryState").filter(code__startswith="AE-").all()}
        self.assertEqual((names["AE-DU"], names["AE-AZ"], names["AE-RK"]), ("Dubai", "Abu Dhabi", "Ras Al Khaimah"))


class TestAeVat201Return(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.uae = await Country.filter(code="ARE").first()
        self.usa = await Country.filter(code="USA").first()
        self.aed = await get_model("Currency").filter(name="AED").include_archived().first()
        States = get_model("CountryState")
        self.dubai = await States.filter(code="AE-DU").first()
        self.abu_dhabi = await States.filter(code="AE-AZ").first()
        self.company = (await get_model("Company").create(
            name=f"Dubai Trading LLC {uuid.uuid4().hex[:4]}", currency=self.aed.id, country=self.uae.id,
            state=self.dubai.id, tax_number="100000000000003",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_ae").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        self.taxes = {t.identifier: t for t in await get_model("Tax").filter(identifier__startswith="ae_").all()}
        self.goods = await self._variant("Steel coil", "Goods", "ae_vat_5", "ae_input_vat_5")
        self.service = await self._variant("Consulting", "Services", "ae_vat_5", "ae_input_vat_5")
        self.phones = await self._variant("Smartphones", "Goods", "ae_vat_rc_domestic", "ae_input_vat_rc_domestic")
        self.home = await self._contact(self.uae)
        self.abroad = await self._contact(self.usa)

    async def _variant(self, name, supply, sale, purchase):
        product = (await get_model("Product").create(
            name=name, supply_type=supply,
            sale_taxes=[["link", [self.taxes[sale].id]]],
            purchase_taxes=[["link", [self.taxes[purchase].id]]],
        ))[0]
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _contact(self, country):
        return (await get_model("Contact").create(
            name="Partner", country=country.id, is_customer=True, is_vendor=True,
            tax_number="100000000000099" if country.id == self.uae.id else None,
        ))[0]

    async def _branch_journal(self, state):
        Journal = get_model("Journal")
        sales = await Journal.resolve_default(self.company.id, "Sale")
        sequence = (await get_model("Sequence").create(
            identifier=f"ae_branch_{uuid.uuid4().hex[:6]}", prefix="AD-", size=4, next_number=1,
        ))[0]
        with as_company(self.company.id):
            return (await Journal.create(
                name="Sales — Abu Dhabi", type="Sale", company=self.company.id, numbering_sequence=sequence.id,
                default_account=sales.default_account_id, establishment_state=state.id,
            ))[0]

    async def _post(self, contact, variant, amount, doc_type="Customer Invoice", journal=None, **vals):
        Document = get_model("FinancialDocument")
        if journal is None:
            kind = "Purchase" if doc_type == "Vendor Bill" else "Sale"
            journal = await get_model("Journal").resolve_default(self.company.id, kind)
        with as_company(self.company.id):
            document = (await Document.create(
                type=doc_type, contact=contact.id, company=self.company.id, journal=journal.id,
                currency=self.aed.id, date=date.today(), due_date=date.today() + timedelta(days=30), **vals,
            ))[0]
            await document.update(lines=[["create", {
                "description": "Item", "quantity": 1.0, "unit_price": amount, "product": variant.id,
            }]])
            document = await Document.filter(id=document.id).first()
            await document.post()
        return await Document.filter(id=document.id).first()

    async def _boxes(self):
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        data = await wizard._get_report_data()
        return {box["code"]: box["value"] for box in data["statutory_boxes"]}

    async def test_the_return_is_filled_from_what_was_posted(self):
        await self._post(self.home, self.goods, 1000.0)                                   # 1b, Dubai
        await self._post(self.home, self.goods, 400.0, journal=await self._branch_journal(self.abu_dhabi))  # 1a
        await self._post(self.abroad, self.goods, 600.0)                                  # 4, by the rule
        await self._post(self.home, self.goods, 400.0, doc_type="Vendor Bill")            # 9
        await self._post(self.abroad, self.goods, 500.0, doc_type="Vendor Bill")          # 6 and 10
        await self._post(self.abroad, self.service, 200.0, doc_type="Vendor Bill")        # 3 and 10
        await self._post(self.home, self.phones, 300.0, doc_type="Vendor Bill")           # 3 and 10

        boxes = await self._boxes()
        expected = {
            "1": 1400.0, "1V": 70.0, "1a": 400.0, "1aV": 20.0, "1b": 1000.0, "1bV": 50.0, "1c": 0.0,
            "3": 500.0, "3V": 25.0, "4": 600.0, "5": 0.0, "6": 500.0, "6V": 25.0,
            "8": 3000.0, "8V": 120.0,                       # 1400 + 500 + 600 + 500; 70 + 25 + 25
            "9": 400.0, "9V": 20.0, "10": 1000.0, "10V": 50.0, "11": 1400.0, "11V": 70.0,
            "12": 120.0, "13": 70.0, "14": 50.0,
        }
        self.assertEqual({code: round(boxes.get(code, 0.0), 2) for code in expected}, expected)

    async def test_a_supply_with_no_emirate_stops_the_return(self):
        await self.company.update(state=None)
        await self._post(self.home, self.goods, 1000.0)
        with self.assertRaises(UserError):
            await self._boxes()

    async def test_the_domestic_reverse_charge_sale_states_who_accounts_for_the_tax(self):
        invoice = await self._post(self.home, self.phones, 800.0)
        with as_company(self.company.id):
            data = await invoice.report_invoice_data()
        self.assertTrue(data["reverse_charge"])
        self.assertIn("Article 48", data["tax_mentions"][0]["reason"])
        self.assertEqual((await self._boxes())["8V"], 0.0)      # the supplier reports nothing

    async def test_a_credit_note_states_what_it_corrects(self):
        invoice = await self._post(self.home, self.goods, 1000.0)
        with self.assertRaises(UserError):
            await self._post(self.home, self.goods, 200.0, doc_type="Credit Note", source_document=invoice.number)
        first = await self._post(self.home, self.goods, 200.0, doc_type="Credit Note",
                                 source_document=invoice.number, credit_reason="Two coils returned")
        with as_company(self.company.id):
            correction = (await first.report_invoice_data())["credit_correction"]
        self.assertEqual(
            {k: correction[k] for k in ("invoice", "shown", "correct", "difference", "tax", "reason")},
            {"invoice": invoice.number, "shown": 1000.0, "correct": 800.0, "difference": 200.0, "tax": 10.0,
             "reason": "Two coils returned"},
        )
        second = await self._post(self.home, self.goods, 100.0, doc_type="Credit Note",
                                  source_document=invoice.number, credit_reason="Price corrected")
        with as_company(self.company.id):
            correction = (await second.report_invoice_data())["credit_correction"]
        self.assertEqual((correction["shown"], correction["correct"]), (800.0, 700.0))

    async def test_the_regime_follows_articles_59_and_60(self):
        regime = await get_model("InvoiceRegime").filter(identifier="ae_invoice_regime").first()
        self.assertEqual(
            (regime.invoice_title, regime.credit_note_title, regime.company_currency_amounts,
             regime.credit_note_states_correction),
            ("Tax Invoice", "Tax Credit Note", "Every Amount", True),
        )
