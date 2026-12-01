# SPDX-License-Identifier: Apache-2.0
"""Bahrain: the shipped taxes and rules fill the NBR VAT return, and a foreign-currency
invoice states its amounts in dinars.

A Manama company adopts the pack, then sells at home and abroad and buys at home and
abroad. Every box the NBR return asks for is checked against what was posted:

- an export is zero-rated (line 5) by the shipped rule, not by hand;
- imported goods carry VAT paid at customs — recoverable (line 9(a)) and owed to customs,
  never output VAT on the return;
- imports the NBR allows to be deferred are reported on their own line (10) — owed and
  recovered in the same return;
- imported services are reverse-charged — owed and recovered in the same return (line 11(a));
- line 15 is output VAT, reverse charge and deferral included, less recoverable input VAT;
- the lines are the current portal's, not the 2019 return's, and are worked to the fils.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_bh
"""

from datetime import date, timedelta

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class BahrainVatReturnTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.bahrain = await Country.filter(code="BHR").first()
        self.usa = await Country.filter(code="USA").first()
        Currency = get_model("Currency")
        self.bhd = await Currency.filter(name="BHD").include_archived().first()
        self.usd = await Currency.filter(name="USD").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Manama Trading W.L.L.", currency=self.bhd.id, country=self.bahrain.id,
            tax_number="200000000000003",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_bh").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        Tax = get_model("Tax")
        self.taxes = {t.identifier: t for t in await Tax.filter(identifier__startswith="bh_").all()}
        self.goods = await self._variant("Steel coil", "Goods")
        self.service = await self._variant("Consulting", "Services")

    async def _variant(self, name, supply):
        product = (await get_model("Product").create(
            name=name, supply_type=supply,
            sale_taxes=[["link", [self.taxes["bh_vat_10"].id]]],
            purchase_taxes=[["link", [self.taxes["bh_input_vat_10"].id]]],
        ))[0]
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _contact(self, country):
        return (await get_model("Contact").create(
            name="Partner", country=country.id, is_customer=True, is_vendor=True,
        ))[0]

    async def _post(self, contact, variant, amount, doc_type="Customer Invoice", currency=None, rate=1.0):
        FinancialDocument = get_model("FinancialDocument")
        journal_type = "Purchase" if doc_type == "Vendor Bill" else "Sale"
        journal = await get_model("Journal").resolve_default(self.company.id, journal_type)
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type=doc_type, contact=contact.id, company=self.company.id, journal=journal.id,
                currency=(currency or self.bhd).id, exchange_rate=rate, date=date.today(),
                due_date=date.today() + timedelta(days=30),
            ))[0]
            await document.update(lines=[["create", {
                "description": "Item", "quantity": 2.0, "unit_price": amount / 2, "product": variant.id,
            }]])
            document = await FinancialDocument.filter(id=document.id).first()
            await document.post()
        return await FinancialDocument.filter(id=document.id).first()

    async def _post_with_tax(self, contact, variant, amount, tax_identifier):
        """A vendor bill whose line carries the given tax instead of the one the rules pick."""
        FinancialDocument = get_model("FinancialDocument")
        journal = await get_model("Journal").resolve_default(self.company.id, "Purchase")
        tax = self.taxes[tax_identifier]
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type="Vendor Bill", contact=contact.id, company=self.company.id, journal=journal.id,
                currency=self.bhd.id, exchange_rate=1.0, date=date.today(),
                due_date=date.today() + timedelta(days=30),
            ))[0]
            await document.update(lines=[["create", {
                "description": "Item", "quantity": 1.0, "unit_price": amount, "product": variant.id,
                "taxes": [["set", [tax.id]]],
            }]])
            document = await FinancialDocument.filter(id=document.id).first()
            await document.post()
        return document

    async def _boxes(self):
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        data = await wizard._get_report_data()
        return {box["code"]: box["value"] for box in data["statutory_boxes"]}

    async def test_the_return_is_filled_from_what_was_posted(self):
        home = await self._contact(self.bahrain)
        abroad = await self._contact(self.usa)
        await self._post(home, self.goods, 1000.0)                               # 1(a)
        await self._post(abroad, self.goods, 600.0)                              # 5, by the rule
        await self._post(home, self.goods, 400.0, doc_type="Vendor Bill")       # 8(a)
        imported = await self._post(abroad, self.goods, 500.0, doc_type="Vendor Bill")   # 9(a)
        await self._post(abroad, self.service, 200.0, doc_type="Vendor Bill")   # 11(a)
        await self._post_with_tax(abroad, self.goods, 300.0, "bh_input_vat_import_deferred")  # 10
        await self._post_with_tax(home, self.goods, 70.0, "bh_input_vat_nonregistered")       # 13

        boxes = await self._boxes()
        expected = {
            "1a": 1000.0, "1aV": 100.0, "5": 600.0, "7": 1600.0,
            "8a": 400.0, "8aV": 40.0, "9a": 500.0, "9aV": 50.0,
            "10": 300.0, "10V": 30.0,          # deferral: its own line, no longer merged into 9
            "11a": 200.0, "11aV": 20.0, "13": 70.0,
            "14": 1470.0,                      # 400 + 500 + 300 + 200 + 70
            "RCV": 50.0,                       # reverse charge + deferral; customs VAT is not output
            "15": 10.0,                        # (100 + 50) - (40 + 50 + 30 + 20)
        }
        self.assertEqual({code: round(boxes.get(code, 0.0), 3) for code in expected}, expected)

        # The customs VAT is owed to customs, not to the NBR.
        lines = await get_model("JournalEntryLine").filter(
            entry=imported.entry_id, tax__isnull=False,
        ).prefetch_related("account").all()
        self.assertEqual(
            sorted((l.account.identifier, round(l.debit, 3), round(l.credit, 3)) for l in lines),
            [("import_vat_clearing", 0.0, 50.0), ("vat_input", 50.0, 0.0)],
        )

    async def test_a_foreign_currency_invoice_states_every_amount_in_dinars(self):
        home = await self._contact(self.bahrain)
        invoice = await self._post(home, self.goods, 1000.0, currency=self.usd, rate=0.376)
        with as_company(self.company.id):
            data = await invoice.report_invoice_data()
        dinars = data["company_currency_tax"]
        self.assertTrue(dinars["all_amounts"])
        self.assertEqual(dinars["currency_name"], "BHD")
        line = next(iter(dinars["lines"].values()))
        self.assertEqual((line["unit_price"], line["subtotal"]), (188.0, 376.0))
        self.assertEqual((dinars["subtotal"], dinars["amount"], dinars["total"]), (376.0, 37.6, 413.6))

    async def test_the_regime_uses_the_nbr_wording(self):
        regime = await get_model("InvoiceRegime").filter(identifier="bh_invoice_regime").first()
        self.assertEqual(
            (regime.invoice_title, regime.tax_id_label, regime.require_seller_tax_id),
            ("VAT Invoice", "VAT Account Number", True),
        )

    async def test_the_return_is_worked_to_the_fils(self):
        """The dinar has three decimals, and so does every line of the return."""
        home = await self._contact(self.bahrain)
        await self._post(home, self.goods, 12.345)
        boxes = await self._boxes()
        self.assertEqual((boxes["1a"], boxes["1aV"]), (12.345, 1.235))

    async def test_a_transitional_adjustment_is_reported_at_five_percent(self):
        """A credit note against a 2021 supply at 5% lands on the 5% lines, not the 10% ones."""
        home = await self._contact(self.bahrain)
        FinancialDocument = get_model("FinancialDocument")
        journal = await get_model("Journal").resolve_default(self.company.id, "Sale")
        with as_company(self.company.id):
            note = (await FinancialDocument.create(
                type="Credit Note", contact=home.id, company=self.company.id,
                journal=journal.id, currency=self.bhd.id, exchange_rate=1.0, date=date.today(),
                due_date=date.today(), source_document="INV/2021/0042",  # Art. 54(B)(6)
            ))[0]
            await note.update(lines=[["create", {
                "description": "Return of 2021 supply", "quantity": 1.0, "unit_price": 200.0,
                "product": self.goods.id, "taxes": [["set", [self.taxes["bh_vat_5"].id]]],
            }]])
            note = await FinancialDocument.filter(id=note.id).first()
            await note.post()
        boxes = await self._boxes()
        self.assertEqual((boxes["1b"], boxes["1bV"], boxes["1a"]), (-200.0, -10.0, 0.0))

    async def test_the_printed_return_shows_the_nbr_lines(self):
        """The Tax Return a user prints carries the NBR lines, so a free user can file from it."""
        from fullfinity.engine.reports import generate_pdf_bytes

        home = await self._contact(self.bahrain)
        await self._post(home, self.goods, 1000.0)
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        result = await wizard.action_generate_report()
        admin = await self.ensure_admin_user()
        await admin.update(default_company=self.company.id)
        self.act_as(admin)
        html, _f, _m = await generate_pdf_bytes(
            report_id=result["report_id"], model="TaxReturnWizard",
            report_data=result["report_data"], force_html=True,
        )
        html = html.decode()
        self.assertIn("Standard rated sales at 10%", html)
        self.assertIn("Total VAT due for current period", html)
        self.assertIn("Invoice Basis", html)
