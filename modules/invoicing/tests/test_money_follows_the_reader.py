# SPDX-License-Identifier: Apache-2.0
"""An invoice's amounts are punctuated the way its READER writes numbers.

A currency used to carry its own decimal and thousands separators, and EUR's were the
continental ones — so an English-language Irish invoice printed "€18,40" for eighteen euro
forty, which no English reader writes. The decision: the decimal mark, the thousands
separator and the digit grouping belong to the reader's language; the currency keeps its
symbol, the side the symbol sits on, and its decimal places.

The invoice PDF renders in the customer's language, so these pin it end to end: the same
euro invoice reads €1,234.56 to an English customer and €1.234,56 to a German one, and an
Indian-English customer reads a rupee total in lakh grouping.

Run:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_money_follows_the_reader
"""
import uuid
from datetime import date

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.reports import generate_pdf_bytes
from fullfinity.engine.testing import TestCase


class TestInvoiceMoneyFollowsTheReader(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Account = get_model("Account")
        Currency = get_model("Currency")
        Sequence = get_model("Sequence")

        cls.sfx = uuid.uuid4().hex[:6]
        cls.eur = await Currency.filter(name="EUR").include_archived().first()
        cls.inr = await Currency.filter(name="INR").include_archived().first()
        for currency in (cls.eur, cls.inr):
            if not currency.active:
                await currency.update(active=True)
        cls.company = (await get_model("Company").create(name=f"Reader Money {cls.sfx}", currency=cls.eur.id))[0]
        cls.receivable = (await Account.create(
            name="AR", code=f"RM12-{cls.sfx}", type="Receivable", reconcile=True,
        ))[0]
        cls.income = (await Account.create(name="Sales", code=f"RM40-{cls.sfx}", type="Income"))[0]
        cls.journal = (await get_model("Journal").create(
            name=f"Sales {cls.sfx}", type="Sale", default_account=cls.receivable.id, company=cls.company.id,
            currency=cls.eur.id,
            numbering_sequence=(await Sequence.create(
                identifier=f"rm_inv_{cls.sfx}", prefix=f"RM{cls.sfx}-", size=4, next_number=1,
            ))[0].id,
        ))[0]

    async def _language(self, code):
        with elevate():
            return await get_model("Language").filter(code=code).include_archived().first()

    async def _render(self, language_code, currency, amounts):
        """The invoice PDF's HTML for a customer reading `language_code`."""
        with as_company(self.company.id):
            return await self._render_for_company(language_code, currency, amounts)

    async def _render_for_company(self, language_code, currency, amounts):
        language = await self._language(language_code)
        self.assertIsNotNone(language, f"the {language_code} language ships seeded")
        customer = (await get_model("Contact").create(
            name=f"Reader {language_code} {self.sfx}", is_customer=True, language=language.id,
        ))[0]
        invoice = (await get_model("FinancialDocument").create(
            type="Customer Invoice", contact=customer.id, journal=self.journal.id,
            company=self.company.id, currency=currency.id, date=date.today(), due_date=date.today(),
            # A foreign currency needs a rate; its value is irrelevant to how the figures read.
            **({} if currency.id == self.eur.id else {"exchange_rate": 0.011}),
        ))[0]
        await invoice.update(lines=[
            ["create", {"description": f"Item {i}", "quantity": 1.0, "unit_price": amount,
                        "account": self.income.id}]
            for i, amount in enumerate(amounts)
        ])
        report = await get_model("ReportAction").filter(identifier="financial_document_print").first()
        await report.update(report_type="HTML")  # inspect HTML directly; rolled back
        content, _filename, _mimetype = await generate_pdf_bytes(
            report_id=report.id, model="FinancialDocument", instance_ids=[invoice.id],
        )
        return content.decode()

    async def test_an_english_reader_sees_a_point_and_comma_groups(self):
        html = await self._render("en", self.eur, [1234.56, 18.40])
        self.assertIn("€1,234.56", html)
        self.assertIn("€18.40", html)
        # The continental punctuation the currency used to impose is gone for this reader.
        self.assertNotIn("€18,40", html)
        self.assertNotIn("€1.234,56", html)

    async def test_a_german_reader_sees_a_comma_and_point_groups(self):
        html = await self._render("de", self.eur, [1234.56, 18.40])
        # The euro keeps its own symbol position (Before) — only the punctuation moves.
        self.assertIn("€1.234,56", html)
        self.assertIn("€18,40", html)
        self.assertNotIn("€1,234.56", html)

    async def test_an_indian_english_reader_groups_in_lakhs(self):
        html = await self._render("en-IN", self.inr, [1234567.89])
        symbol = self.inr.symbol
        self.assertIn(f"{symbol}12,34,567.89", html)
        self.assertNotIn(f"{symbol}1,234,567.89", html)
