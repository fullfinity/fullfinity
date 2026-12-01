# SPDX-License-Identifier: Apache-2.0
"""What a document derives holds however it was raised — not only on the form.

A form effect runs only when a person changes a field on a screen. An invoice raised through
the REST API, an import or an assistant never runs one, so every value only an effect filled
came out missing: a line priced 0 and posting to the default income account instead of its
product category's, a document with no terms, a payment on the wrong ledger. Each of those
is an editable stored compute now; these drive the API path (create with the trigger only),
the caller's own value standing, a later write of the trigger re-deriving, and the form path.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_lines_derive_on_every_path
"""

import uuid
from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class DerivesOnEveryPathBase(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.tag = uuid.uuid4().hex[:6]
        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        Account = get_model("Account")
        Tax = get_model("Tax")
        cls.category_income = (await Account.create(
            name=f"Derive Income {cls.tag}", code=f"47{cls.tag[:4]}", type="Income",
        ))[0]
        cls.category_expense = (await Account.create(
            name=f"Derive Expense {cls.tag}", code=f"57{cls.tag[:4]}", type="Expense",
        ))[0]
        cls.category = (await get_model("ProductCategory").create(
            name=f"Derive Category {cls.tag}",
            income_account=cls.category_income.id,
            expense_account=cls.category_expense.id,
        ))[0]
        cls.sale_tax = (await Tax.create(name=f"Derive Sale VAT {cls.tag}", rate=20.0))[0]
        cls.purchase_tax = (await Tax.create(
            name=f"Derive Purchase VAT {cls.tag}", rate=5.0, applies_on="Purchase",
        ))[0]
        cls.product = (await get_model("Product").create(
            name=f"Derive Widget {cls.tag}", sale_price=40.0, cost_price=25.0,
            category=cls.category.id, track_inventory=False,
            currency=cls.company.currency.id,
        ))[0]
        await cls.product.update(
            sale_taxes=[["link", [cls.sale_tax.id]]],
            purchase_taxes=[["link", [cls.purchase_tax.id]]],
        )
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()
        await cls.product.fetch_related("uom")
        UoM = get_model("UoM")
        cls.unit = cls.product.uom
        cls.dozen = await UoM.filter(category=cls.unit.category_id, factor=12.0).first()
        cls.customer = (await get_model("Contact").create(name=f"Derive Customer {cls.tag}"))[0]

    async def _journal(self, name, journal_type, **extra):
        sequence = (await get_model("Sequence").create(
            identifier=f"derive_{journal_type.lower()}_{uuid.uuid4().hex[:8]}",
            prefix=f"DV{uuid.uuid4().hex[:3]}-", size=4, next_number=1,
        ))[0]
        return (await get_model("Journal").create(
            name=name, type=journal_type, company=self.company.id,
            numbering_sequence=sequence.id, **extra,
        ))[0]

    async def _document(self, doc_type="Customer Invoice", **extra):
        return (await get_model("FinancialDocument").create(
            type=doc_type, contact=self.customer.id, **extra,
        ))[0]


class InvoiceLineDerivesFromProductTest(DerivesOnEveryPathBase):

    async def test_an_api_line_carries_what_the_product_decides(self):
        Line = get_model("FinancialDocumentLine")
        invoice = await self._document()
        line = (await Line.create(financial_document=invoice.id, product=self.variant.id))[0]
        line = await Line.filter(id=line.id).prefetch_related("taxes").first()

        self.assertEqual(line.description, self.variant.display_name)
        self.assertEqual(line.uom_id, self.unit.id)
        self.assertEqual(line.unit_price, 40.0, "0 here is the line the API used to store")
        self.assertEqual(
            line.account_id, self.category_income.id,
            "the product category's income account — not the company default posting picks",
        )
        self.assertEqual([t.id for t in line.taxes], [self.sale_tax.id])

    async def test_a_bill_line_takes_the_purchase_side(self):
        Line = get_model("FinancialDocumentLine")
        bill = await self._document("Vendor Bill")
        line = (await Line.create(financial_document=bill.id, product=self.variant.id))[0]
        line = await Line.filter(id=line.id).prefetch_related("taxes").first()

        self.assertEqual(line.unit_price, 25.0, "a bill is priced at cost")
        self.assertEqual(line.account_id, self.category_expense.id)
        self.assertEqual([t.id for t in line.taxes], [self.purchase_tax.id])

    async def test_what_the_caller_gives_stands(self):
        Line = get_model("FinancialDocumentLine")
        invoice = await self._document()
        line = (await Line.create(
            financial_document=invoice.id, product=self.variant.id,
            description="As agreed", unit_price=33.0, taxes=[["set", []]],
        ))[0]
        line = await Line.filter(id=line.id).prefetch_related("taxes").first()

        self.assertEqual(line.description, "As agreed")
        self.assertEqual(line.unit_price, 33.0)
        self.assertEqual(list(line.taxes or []), [], "an empty set is an answer: untaxed")
        # A write that is not the product leaves a negotiated price alone.
        await line.update(quantity=4.0)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.unit_price, 33.0)

    async def test_changing_the_product_or_unit_derives_again(self):
        Line = get_model("FinancialDocumentLine")
        other = (await get_model("Product").create(
            name=f"Derive Other {self.tag}", sale_price=7.0, track_inventory=False,
            currency=self.company.currency.id,
        ))[0]
        other_variant = await get_model("ProductVariant").filter(product=other.id).first()
        invoice = await self._document()
        line = (await Line.create(
            financial_document=invoice.id, product=other_variant.id, unit_price=99.0,
        ))[0]

        await line.update(product=self.variant.id)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.unit_price, 40.0)
        self.assertEqual(line.description, self.variant.display_name)

        if self.dozen is None:
            self.skipTest("no 12× unit in the product's unit category")
        await line.update(uom=self.dozen.id)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(
            line.unit_price, 480.0, f"a dozen costs twelve of the base unit (got {line.unit_price}, uom {line.uom_id} vs {self.dozen.id})"
        )

    async def test_a_free_text_line_keeps_its_price_when_its_unit_changes(self):
        Line = get_model("FinancialDocumentLine")
        invoice = await self._document()
        line = (await Line.create(
            financial_document=invoice.id, description="Consulting", unit_price=150.0,
            uom=self.unit.id,
        ))[0]
        if self.dozen is not None:
            await line.update(uom=self.dozen.id)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.unit_price, 150.0)
        self.assertEqual(line.description, "Consulting")

    async def test_the_form_derives_the_same_line(self):
        Line = get_model("FinancialDocumentLine")
        invoice = await self._document()
        on_form = await Line.new({"financial_document": invoice.id, "product": self.variant.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("product")

        self.assertEqual(on_form.unit_price, 40.0)
        self.assertEqual(on_form.account.id, self.category_income.id)
        self.assertEqual(on_form.description, self.variant.display_name)
        for field in ("unit_price", "account", "description", "uom", "taxes"):
            self.assertIn(field, changed, f"{field} derived but never reported to the browser")

    async def test_a_page_of_lines_costs_about_what_one_does(self):
        Document = get_model("FinancialDocument")
        variants = []
        for index in range(6):
            product = (await get_model("Product").create(
                name=f"Derive Page {self.tag} {index}", sale_price=10.0 + index,
                category=self.category.id, track_inventory=False,
                currency=self.company.currency.id,
            ))[0]
            variants.append(await get_model("ProductVariant").filter(product=product.id).first())

        async def raise_invoice(count):
            commands = [
                ["create", {"product": variants[i % len(variants)].id, "quantity": 1 + i}]
                for i in range(count)
            ]
            async with self.count_queries() as statements:
                await Document.create(type="Customer Invoice", contact=self.customer.id, lines=commands)
                await Document.flush()
            return statements

        one = await raise_invoice(1)
        thirty = await raise_invoice(30)
        # A ceiling with headroom (see TestCase.count_queries): a lookup per line coming
        # back — a category, a role, a product read for each — blows straight through it.
        self.assertLessEqual(len(thirty) - len(one), 60, "\n".join(thirty))


class DocumentHeaderDerivesTest(DerivesOnEveryPathBase):

    async def test_an_api_document_has_its_journal_currency_and_terms(self):
        CompanyConfig = get_model("CompanyConfig")
        with elevate():
            await CompanyConfig.set_value(
                "default_terms_conditions", "<p>Pay within terms.</p>", self.company.id
            )
        invoice = await self._document()
        bill = await self._document("Vendor Bill")

        self.assertEqual(invoice.currency_id, self.company.currency.id)
        self.assertEqual(invoice.exchange_rate, 1.0)
        self.assertEqual(invoice.terms_conditions, "<p>Pay within terms.</p>")
        Journal = get_model("Journal")
        self.assertEqual(
            invoice.journal_id, (await Journal.resolve_default(self.company.id, "Sale")).id
        )
        self.assertEqual(
            bill.journal_id, (await Journal.resolve_default(self.company.id, "Purchase")).id
        )

    async def test_a_given_journal_and_rate_stand(self):
        Journal = get_model("Journal")
        other_sale = await self._journal(f"Derive Sale Two {self.tag}", "Sale")
        invoice = await self._document(journal=other_sale.id, exchange_rate=1.0)
        self.assertEqual(invoice.journal_id, other_sale.id)

    async def test_a_foreign_document_books_at_the_rate_on_file(self):
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")
        with elevate():
            foreign = await (
                Currency.filter(name__neq=self.company.currency.name).include_archived()
                .order_by("id ASC").first()
            )
            if not foreign.active:
                await foreign.update(active=True)
            await CurrencyRate.create(
                currency=foreign.id, company=self.company.id, date=date(2024, 2, 3), rate=0.25,
            )
        invoice = await self._document(currency=foreign.id, date=date(2024, 2, 3))
        self.assertEqual(invoice.exchange_rate, 0.25)

        # Moving it back to the company's currency re-rates it — the write path.
        await invoice.update(currency=self.company.currency.id)
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual(invoice.exchange_rate, 1.0)

    async def test_the_form_picks_the_journal_for_the_type(self):
        Document = get_model("FinancialDocument")
        invoice = await self._document()
        on_form = await Document.new({"id": invoice.id, "type": "Vendor Bill"}, False)
        on_form, changed = await on_form.trigger_ui_effects("type")
        purchase = await get_model("Journal").resolve_default(self.company.id, "Purchase")
        self.assertEqual(on_form.journal.id, purchase.id)
        self.assertIn("journal", changed)


class PaymentDerivesTest(DerivesOnEveryPathBase):

    async def _payment(self, **vals):
        journal = await get_model("Journal").resolve_default(self.company.id, "Bank")
        return (await get_model("Payment").create(
            contact=self.customer.id, journal=journal.id, total_amount=10.0, **vals,
        ))[0]

    async def test_the_partner_follows_the_direction(self):
        received = await self._payment(type="Receive")
        sent = await self._payment(type="Send")
        refund = await self._payment(type="Send", partner_type="Customer")
        self.assertEqual(received.partner_type, "Customer")
        self.assertEqual(sent.partner_type, "Vendor")
        self.assertEqual(refund.partner_type, "Customer", "a named partner stands")
        self.assertEqual(received.exchange_rate, 1.0)

        await received.update(type="Send")
        received = await get_model("Payment").filter(id=received.id).first()
        self.assertEqual(received.partner_type, "Vendor")


class JournalEntryCurrencyTest(DerivesOnEveryPathBase):

    async def test_an_entry_takes_its_journals_currency(self):
        Journal = get_model("Journal")
        Currency = get_model("Currency")
        with elevate():
            foreign = await (
                Currency.filter(name__neq=self.company.currency.name).include_archived()
                .order_by("id ASC").first()
            )
        misc = await Journal.resolve_default(self.company.id, "Miscellaneous")
        foreign_bank = await self._journal(
            f"Derive FX Bank {self.tag}", "Bank", currency=foreign.id
        )
        Entry = get_model("JournalEntry")
        home_entry = (await Entry.create(journal=misc.id, date=date.today()))[0]
        fx_entry = (await Entry.create(journal=foreign_bank.id, date=date.today()))[0]
        self.assertEqual(home_entry.currency_id, self.company.currency.id)
        self.assertEqual(fx_entry.currency_id, foreign.id)


class RecurringEntryDerivesTest(DerivesOnEveryPathBase):

    async def test_a_schedule_and_its_lines_derive_on_create(self):
        Entry = get_model("RecurringEntry")
        Line = get_model("RecurringEntryLine")
        bill_schedule = (await Entry.create(
            name=f"Derive Rent {self.tag}", contact=self.customer.id, type="Vendor Bill",
        ))[0]
        purchase = await get_model("Journal").resolve_default(self.company.id, "Purchase")
        self.assertEqual(bill_schedule.journal_id, purchase.id)

        line = (await Line.create(recurring_entry=bill_schedule.id, product=self.product.id))[0]
        line = await Line.filter(id=line.id).prefetch_related("taxes").first()
        self.assertEqual(line.description, self.product.display_name)
        self.assertEqual(line.account_id, self.category_expense.id)
        self.assertEqual(line.unit_price, 25.0, "a bill schedule is priced at cost")
        self.assertEqual([t.id for t in line.taxes], [self.purchase_tax.id])

        # A schedule's type changing moves it to that side's journal.
        await bill_schedule.update(type="Customer Invoice")
        bill_schedule = await Entry.filter(id=bill_schedule.id).first()
        sale = await get_model("Journal").resolve_default(self.company.id, "Sale")
        self.assertEqual(bill_schedule.journal_id, sale.id)
