# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""An invoice from one company of the database to another creates the other's bill.

Pinned here: the bill is the receiving company's own draft (its company, its vendor — the
contact standing for the seller —, the invoice's number as its reference, the same lines);
a credit note creates a debit note; nothing is created when the receiver does not take bills
or the seller cannot be named; cancelling the invoice cancels the bill, posted or not;
posting again after a reset brings the same bill back rather than a second one; a product
the receiver cannot buy is carried as a described line and the bill says so; and both
documents show each other, from inside each company alone.

Run: ./fullfinity-server -c config.yaml test --module intercompany
"""

import uuid
from datetime import date

from fullfinity.engine.base import ValidationError, as_company, get_model
from fullfinity.engine.testing import TestCase


class IntercompanyFixture(TestCase):
    """Two companies of one database, each with the contact that stands for it."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Company = get_model("Company")
        Contact = get_model("Contact")
        sfx = uuid.uuid4().hex[:6]
        home = await Company.filter().order_by("id ASC").first()
        cls.seller = (await Company.create(name=f"IC Seller {sfx}", currency=home.currency_id))[0]
        cls.buyer = (await Company.create(name=f"IC Buyer {sfx}", currency=home.currency_id))[0]
        cls.seller_contact = (await Contact.create(
            name=f"IC Seller {sfx} (Group)", company=None, is_customer=True, is_vendor=True,
        ))[0]
        cls.buyer_contact = (await Contact.create(
            name=f"IC Buyer {sfx} (Group)", company=None, is_customer=True, is_vendor=True,
        ))[0]
        await Company.update([cls.seller], intercompany_contact=cls.seller_contact.id)
        await Company.update([cls.buyer], intercompany_contact=cls.buyer_contact.id)
        product = (await get_model("Product").create(name=f"IC Widget {sfx}"))[0]
        cls.product = product
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def _invoice(self, doc_type="Customer Invoice", quantity=2.0, price=50.0, variant=None, post=True):
        FinancialDocument = get_model("FinancialDocument")
        with as_company(self.seller.id):
            invoice = (await FinancialDocument.create(
                type=doc_type, contact=self.buyer_contact.id, company=self.seller.id, date=date.today(),
            ))[0]
            await invoice.update(lines=[["create", {
                "product": (variant or self.variant).id, "quantity": quantity, "unit_price": price,
            }]])
            if post:
                await invoice.post()
            return await FinancialDocument.filter(id=invoice.id).first()

    async def _mirror_of(self, document):
        link = await get_model("IntercompanyDocumentLink").filter(source=document.id).first()
        if not link or not link.mirror_id:
            return None
        with as_company(link.mirror_company_id):
            return await get_model("FinancialDocument").filter(id=link.mirror_id).prefetch_related("lines").first()

    async def _notes(self, document):
        return [
            m.content for m in await get_model("Message").filter(
                model="FinancialDocument", document=document.id, message_type="Note",
            ).all()
        ]


class InvoiceCreatesBillTest(IntercompanyFixture):

    async def test_posting_an_invoice_creates_the_buyers_draft_bill(self):
        invoice = await self._invoice(quantity=3.0, price=40.0)
        bill = await self._mirror_of(invoice)
        self.assertIsNotNone(bill, "the buyer should have a bill for the invoice")
        self.assertEqual(bill.type, "Vendor Bill")
        self.assertEqual(bill.state, "Draft")
        self.assertEqual(bill.company_id, self.buyer.id)
        self.assertEqual(bill.contact_id, self.seller_contact.id)
        self.assertEqual(bill.reference, invoice.number)
        product_lines = [line for line in bill.lines if line.display_type == "Product"]
        self.assertEqual(len(product_lines), 1)
        self.assertEqual(product_lines[0].product_id, self.variant.id)
        self.assertAlmostEqual(product_lines[0].quantity, 3.0)
        self.assertAlmostEqual(product_lines[0].unit_price, 40.0)
        self.assertAlmostEqual(bill.subtotal, invoice.subtotal)

    async def test_a_credit_note_creates_a_debit_note(self):
        credit = await self._invoice(doc_type="Credit Note", quantity=1.0, price=10.0)
        debit = await self._mirror_of(credit)
        self.assertIsNotNone(debit)
        self.assertEqual(debit.type, "Debit Note")
        self.assertEqual(debit.company_id, self.buyer.id)

    async def test_a_buyer_that_takes_no_bills_gets_none(self):
        await get_model("Company").update([self.buyer], intercompany_receive_bills=False)
        invoice = await self._invoice()
        self.assertIsNone(await self._mirror_of(invoice))

    async def test_an_invoice_to_an_ordinary_customer_creates_nothing(self):
        FinancialDocument = get_model("FinancialDocument")
        customer = (await get_model("Contact").create(name="IC Outside Customer", is_customer=True))[0]
        with as_company(self.seller.id):
            invoice = (await FinancialDocument.create(
                type="Customer Invoice", contact=customer.id, company=self.seller.id, date=date.today(),
            ))[0]
            await invoice.update(lines=[["create", {"product": self.variant.id, "quantity": 1.0, "unit_price": 5.0}]])
            await invoice.post()
        self.assertIsNone(await self._mirror_of(invoice))

    async def test_a_seller_with_no_contact_creates_no_bill_and_says_why(self):
        await get_model("Company").update([self.seller], intercompany_contact=None)
        invoice = await self._invoice()
        self.assertIsNone(await self._mirror_of(invoice))
        notes = await self._notes(invoice)
        self.assertTrue(any("Inter-Company Contact" in (note or "") for note in notes), notes)

    async def test_a_bill_never_creates_anything_back(self):
        invoice = await self._invoice()
        bill = await self._mirror_of(invoice)
        with as_company(self.buyer.id):
            await bill.post()
        Link = get_model("IntercompanyDocumentLink")
        self.assertEqual(await Link.filter(source=bill.id).count(), 0)
        link = await Link.filter(source=invoice.id).first()
        with as_company(self.buyer.id):
            posted = await get_model("FinancialDocument").filter(id=bill.id).first()
        self.assertEqual(link.mirror_number, posted.number)


class CancellingTest(IntercompanyFixture):

    async def test_cancelling_the_invoice_cancels_the_draft_bill(self):
        invoice = await self._invoice()
        with as_company(self.seller.id):
            await invoice.cancel()
        bill = await self._mirror_of(invoice)
        self.assertEqual(bill.state, "Cancelled")

    async def test_cancelling_the_invoice_cancels_a_posted_bill(self):
        invoice = await self._invoice()
        bill = await self._mirror_of(invoice)
        with as_company(self.buyer.id):
            await bill.post()
        with as_company(self.seller.id):
            await invoice.cancel()
        self.assertEqual((await self._mirror_of(invoice)).state, "Cancelled")

    async def test_posting_again_after_a_reset_brings_the_same_bill_back(self):
        invoice = await self._invoice(quantity=2.0)
        first = await self._mirror_of(invoice)
        FinancialDocument = get_model("FinancialDocument")
        with as_company(self.seller.id):
            await invoice.cancel()
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            await invoice.reset()
            invoice = await FinancialDocument.filter(id=invoice.id).prefetch_related("lines").first()
            await invoice.lines[0].update(quantity=5.0)
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            await invoice.post()
        again = await self._mirror_of(invoice)
        self.assertEqual(again.id, first.id)
        self.assertEqual(again.state, "Draft")
        self.assertEqual(
            await get_model("IntercompanyDocumentLink").filter(source=invoice.id).count(), 1,
        )
        product_lines = [line for line in again.lines if line.display_type == "Product"]
        self.assertEqual([line.quantity for line in product_lines], [5.0])


class LinesTest(IntercompanyFixture):

    async def test_a_product_the_buyer_cannot_buy_becomes_a_described_line(self):
        Product = get_model("Product")
        own = (await Product.create(name="IC Seller-only Part", company=self.seller.id))[0]
        variant = await get_model("ProductVariant").filter(product=own.id).first()
        invoice = await self._invoice(variant=variant, quantity=1.0, price=30.0)
        bill = await self._mirror_of(invoice)
        line = next(line for line in bill.lines if line.display_type == "Product")
        self.assertIsNone(line.product_id)
        self.assertIsNotNone(line.account_id, "the line still needs an account to post to")
        self.assertAlmostEqual(line.unit_price, 30.0)
        notes = await self._notes(bill)
        self.assertTrue(any("IC Seller-only Part" in (note or "") for note in notes), notes)


class ShowingTheOtherSideTest(IntercompanyFixture):

    async def test_each_document_names_the_other_from_inside_its_own_company(self):
        invoice = await self._invoice()
        bill = await self._mirror_of(invoice)
        FinancialDocument = get_model("FinancialDocument")
        with as_company(self.seller.id):
            seen = await FinancialDocument.filter(id=invoice.id).first()
            self.assertEqual(seen.intercompany_document, f"Draft bill in {self.buyer.name}")
        with as_company(self.buyer.id):
            seen = await FinancialDocument.filter(id=bill.id).first()
            self.assertEqual(seen.intercompany_document, f"{invoice.number} from {self.seller.name}")

    async def test_opening_it_from_the_other_company_says_which_company_to_select(self):
        invoice = await self._invoice()
        with as_company(self.seller.id):
            with self.assertRaises(Exception) as raised:
                await invoice.action_open_intercompany_document()
        self.assertIn(self.buyer.name, str(raised.exception))


class ContactValidationTest(IntercompanyFixture):

    async def test_the_contact_must_be_shared(self):
        private = (await get_model("Contact").create(name="IC Private", company=self.seller.id))[0]
        with self.assertRaises(ValidationError):
            await get_model("Company").update([self.buyer], intercompany_contact=private.id)

    async def test_a_contact_stands_for_one_company(self):
        with self.assertRaises(ValidationError):
            await get_model("Company").update([self.buyer], intercompany_contact=self.seller_contact.id)
