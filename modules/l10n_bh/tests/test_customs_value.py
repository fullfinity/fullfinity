# SPDX-License-Identifier: Apache-2.0
"""Bahrain: import VAT is levied on the customs value, not on the supplier's price.

Customs assesses VAT on the goods' value at the border — cost, insurance and freight plus the
duty — and states it in dinars at its own rate. A bill from a foreign supplier is in dollars
for the goods alone. So the VAT on the return, the ledger and the customs payment can only
agree when the import tax is worked out on the declaration's figure, in dinars, to the fils:

- the import VAT on a dollar bill is 10% of the dinar customs value, booked as entered;
- the return reports that customs value on line 9(a), not the converted bill;
- a Customs Value nothing would read — no import tax, or on a sale — refuses to post;
- a database that already had the pack's import taxes gets them levied on the customs value
  (the ledger entry this file is the fixture for).

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_bh -k test_customs_value
"""

from datetime import date, timedelta

from fullfinity.engine.base import UserError, ValidationError, as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class BahrainCustomsValueTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.bahrain = await Country.filter(code="BHR").first()
        self.usa = await Country.filter(code="USA").first()
        Currency = get_model("Currency")
        self.bhd = await Currency.filter(name="BHD").include_archived().first()
        self.usd = await Currency.filter(name="USD").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Manama Imports W.L.L.", currency=self.bhd.id, country=self.bahrain.id,
            tax_number="200000000000003",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_bh").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        Tax = get_model("Tax")
        self.taxes = {t.identifier: t for t in await Tax.filter(identifier__startswith="bh_").all()}
        product = (await get_model("Product").create(name="Steel coil", supply_type="Goods"))[0]
        self.goods = await get_model("ProductVariant").filter(product=product.id).first()
        self.supplier = (await get_model("Contact").create(
            name="Ohio Steel Inc.", country=self.usa.id, is_vendor=True, is_customer=True,
        ))[0]

    async def _document(self, tax_identifier, customs_value, doc_type="Vendor Bill",
                        currency=None, rate=1.0, unit_price=1000.0):
        FinancialDocument = get_model("FinancialDocument")
        journal_type = "Purchase" if doc_type == "Vendor Bill" else "Sale"
        journal = await get_model("Journal").resolve_default(self.company.id, journal_type)
        with as_company(self.company.id):
            document = (await FinancialDocument.create(
                type=doc_type, contact=self.supplier.id, company=self.company.id, journal=journal.id,
                currency=(currency or self.bhd).id, exchange_rate=rate, date=date.today(),
                due_date=date.today() + timedelta(days=30),
            ))[0]
            line = {
                "description": "Steel coil", "quantity": 1.0, "unit_price": unit_price,
                "product": self.goods.id, "customs_value": customs_value,
            }
            if tax_identifier:
                line["taxes"] = [["set", [self.taxes[tax_identifier].id]]]
            await document.update(lines=[["create", line]])
        return await FinancialDocument.filter(id=document.id).first()

    async def _refused(self, document):
        try:
            with as_company(self.company.id):
                await document.post()
        except UserError as error:
            return str(error)
        self.fail("posting was not refused")

    async def _boxes(self):
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        data = await wizard._get_report_data()
        return {box["code"]: box["value"] for box in data["statutory_boxes"]}

    async def test_import_vat_on_a_dollar_bill_is_levied_on_the_dinar_customs_value(self):
        # $1,000 of steel at 0.376 is BD 376.000; customs assessed BD 450.123 with freight,
        # insurance and duty, so the VAT due at the border is BD 45.012.
        bill = await self._document(
            "bh_input_vat_import_customs", 450.123, currency=self.usd, rate=0.376,
        )
        self.assertTrue(bill.levies_customs_value)
        with as_company(self.company.id):
            await bill.post()
        bill = await get_model("FinancialDocument").filter(id=bill.id).first()

        lines = await get_model("JournalEntryLine").filter(
            entry=bill.entry_id, tax__isnull=False,
        ).prefetch_related("account").all()
        self.assertEqual(
            sorted(
                (l.account.identifier, round(l.debit, 3), round(l.credit, 3), round(l.tax_base, 3))
                for l in lines
            ),
            [("import_vat_clearing", 0.0, 45.012, 450.123), ("vat_input", 45.012, 0.0, 450.123)],
        )
        # The bill itself is untouched: the supplier is owed the goods, not the VAT.
        self.assertEqual(round(bill.total_amount, 2), 1000.0)

        boxes = await self._boxes()
        self.assertEqual((round(boxes["9a"], 3), round(boxes["9aV"], 3)), (450.123, 45.012))

    async def test_a_deferred_import_is_owed_and_recovered_on_the_customs_value(self):
        bill = await self._document("bh_input_vat_import_deferred", 812.5, unit_price=700.0)
        with as_company(self.company.id):
            await bill.post()
        boxes = await self._boxes()
        self.assertEqual(
            (round(boxes["10"], 3), round(boxes["10V"], 3), round(boxes["RCV"], 3)),
            (812.5, 81.25, 81.25),
        )

    async def test_without_a_customs_value_the_import_vat_falls_back_to_the_net(self):
        bill = await self._document("bh_input_vat_import_customs", None, unit_price=500.0)
        with as_company(self.company.id):
            await bill.post()
        boxes = await self._boxes()
        self.assertEqual((round(boxes["9a"], 3), round(boxes["9aV"], 3)), (500.0, 50.0))

    async def test_a_customs_value_nothing_reads_refuses_to_post(self):
        domestic = await self._document("bh_input_vat_10", 450.0)
        self.assertIn("no import VAT", await self._refused(domestic))

        invoice = await self._document("bh_vat_10", 450.0, doc_type="Customer Invoice")
        self.assertIn("only a bill for imported goods", await self._refused(invoice))

    async def test_only_a_self_assessed_tax_can_be_levied_on_the_customs_value(self):
        try:
            await self.taxes["bh_input_vat_10"].update(levied_on_customs_value=True)
        except ValidationError as error:
            self.assertIn("self-assessed", str(error))
        else:
            self.fail("a charged tax was levied on the customs value")

    async def test_an_existing_database_gets_its_import_taxes_levied_on_the_customs_value(self):
        from fullfinity.modules.l10n_bh.migrations import ship_customs_value

        Tax = get_model("Tax")
        shipped = ("bh_input_vat_import_customs", "bh_input_vat_import_deferred", "bh_input_vat_import_customs_5")
        with elevate():
            await Tax.filter(identifier__in=list(shipped)).update(levied_on_customs_value=False)
            await ship_customs_value(None)
            flags = {
                tax.identifier: tax.levied_on_customs_value
                for tax in await Tax.filter(identifier__in=list(shipped) + ["bh_input_vat_rc_import"]).all()
            }
        self.assertEqual(flags, {
            "bh_input_vat_import_customs": True,
            "bh_input_vat_import_deferred": True,
            "bh_input_vat_import_customs_5": True,
            # Imported services are reverse-charged on the price: nothing to carry.
            "bh_input_vat_rc_import": False,
        })
