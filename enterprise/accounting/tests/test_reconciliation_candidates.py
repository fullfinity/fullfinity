# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Which payments and documents Bank Reconciliation offers as a line's match candidates.

A candidate must plausibly BE the line's money: it moves money the same way and has the
line's exact amount, the line's contact, or its number/reference in the bank's text. A
payment from another customer for a fraction of the amount, dated near the line, used to be
offered as a 26% match. Open invoices and bills are candidates too, and matching one records
its payment.
"""

from datetime import date, timedelta
import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class ReconciliationCandidatesBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")

        cls.usd = await Currency.filter(name__eq="USD").first() or await Currency.filter().first()
        cls.company = await Company.create(name="Recon Candidates Co", currency=cls.usd.id)

        cls.receivable = await Account.create(name="AR-RC", code="1100-RC", type="Receivable", reconcile=True)
        cls.payable = await Account.create(name="AP-RC", code="2000-RC", type="Payable", reconcile=True)
        cls.income = await Account.create(name="Income-RC", code="4000-RC", type="Income")
        cls.expense = await Account.create(name="Expense-RC", code="6000-RC", type="Expense")
        cls.bank = await Account.create(name="Bank-RC", code="1000-RC", type="Bank and Cash", reconcile=True)

        u = str(uuid.uuid4())[:8]
        seq = lambda p: Sequence.create(identifier=f"rc_{p}_{u}", prefix=f"RC{p.upper()}-", size=4, next_number=1)
        cls.sale_journal = await Journal.create(
            name="Sale-RC", type="Sale", default_account=cls.receivable.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=(await seq("inv")).id,
            reversal_numbering_sequence=(await seq("rev")).id,
        )
        cls.purchase_journal = await Journal.create(
            name="Purchase-RC", type="Purchase", default_account=cls.payable.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=(await seq("bill")).id,
            reversal_numbering_sequence=(await seq("brev")).id,
        )
        cls.bank_journal = await Journal.create(
            name="Bank-RC", type="Bank", default_account=cls.bank.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=(await seq("bnk")).id,
        )

        cls.aurora = await Contact.create(name="Aurora RC", is_customer=True)
        cls.ava = await Contact.create(name="Ava RC", is_customer=True)
        cls.pinnacle = await Contact.create(name="Pinnacle RC", is_customer=True)
        cls.vendor = await Contact.create(name="Vendor RC", is_vendor=True)
        cls.today = date.today()

    async def _payment(self, contact, amount, type="Receive", days_before=0):
        payment = await get_model("Payment").create(
            type=type, partner_type="Customer" if type == "Receive" else "Vendor",
            contact=contact.id, journal=self.bank_journal.id, company=self.company.id,
            currency=self.usd.id, total_amount=amount, date=self.today - timedelta(days=days_before),
        )
        await payment.post()
        return await get_model("Payment").filter(id=payment.id).first()

    async def _document(self, contact, amount, type="Customer Invoice", reference=None):
        FinancialDocument = get_model("FinancialDocument")
        sale = type in ("Customer Invoice", "Credit Note")
        document = await FinancialDocument.create(
            type=type, contact=contact.id, company=self.company.id, currency=self.usd.id,
            journal=(self.sale_journal if sale else self.purchase_journal).id,
            date=self.today, due_date=self.today + timedelta(days=14), reference=reference,
        )
        await document.update(lines=[["create", {
            "description": "Item", "quantity": 1.0, "unit_price": amount,
            "account": (self.income if sale else self.expense).id,
        }]])
        await document.post()
        return await FinancialDocument.filter(id=document.id).first()

    async def _line(self, amount, contact=None, description="", reference=""):
        statement = await get_model("BankStatement").create(
            name=f"RC-{uuid.uuid4().hex[:6]}", journal=self.bank_journal.id, company=self.company.id,
            date_from=self.today - timedelta(days=30), date_to=self.today, opening_balance=0,
        )
        return await get_model("BankStatementLine").create(
            statement=statement.id, date=self.today, amount=amount,
            contact=contact.id if contact else None, description=description, reference=reference,
        )

    async def _suggestions(self, line):
        recon = await get_model("BankReconciliationData").new({"company": self.company.id})
        result = await recon.action_get_suggestions(statement_line_id=line.id)
        return {s["key"]: s for s in result["suggestions"]}


class TestCandidatesArePlausible(ReconciliationCandidatesBase):
    async def test_other_customers_with_other_amounts_are_not_offered(self):
        """The reported case: a 10,000 deposit from Aurora was offered Ava's 2,338.20 and
        Pinnacle's 3,850.00 — another customer, another amount, nothing in the text."""
        ava_payment = await self._payment(self.ava, 2338.20, days_before=2)
        pinnacle_payment = await self._payment(self.pinnacle, 3850.00)
        line = await self._line(10000.0, contact=self.aurora, description="Incoming transfer - Aurora")

        suggestions = await self._suggestions(line)

        self.assertNotIn(f"payment-{ava_payment.id}", suggestions)
        self.assertNotIn(f"payment-{pinnacle_payment.id}", suggestions)

    async def test_same_contact_is_offered_even_for_a_different_amount(self):
        payment = await self._payment(self.aurora, 4000.0)
        line = await self._line(10000.0, contact=self.aurora)
        self.assertIn(f"payment-{payment.id}", await self._suggestions(line))

    async def test_exact_amount_is_offered_and_ranks_above_contact_only(self):
        exact = await self._payment(self.ava, 777.0)
        partial = await self._payment(self.aurora, 300.0)
        line = await self._line(777.0, contact=self.aurora)
        suggestions = await self._suggestions(line)
        self.assertIn(f"payment-{exact.id}", suggestions)
        self.assertIn(f"payment-{partial.id}", suggestions)
        # Ava's name on the payment costs it, Aurora's earns the partial some, and the exact
        # amount still wins: the bank line's contact is often a guess from its text.
        self.assertGreater(suggestions[f"payment-{exact.id}"]["score"],
                           suggestions[f"payment-{partial.id}"]["score"])

    async def test_number_in_the_bank_text_is_offered(self):
        payment = await self._payment(self.pinnacle, 512.0)
        line = await self._line(900.0, description=f"Transfer ref {payment.number} thanks")
        self.assertIn(f"payment-{payment.id}", await self._suggestions(line))

    async def test_money_going_the_other_way_is_never_offered(self):
        sent = await self._payment(self.aurora, 650.0, type="Send")
        line = await self._line(650.0, contact=self.aurora)
        self.assertNotIn(f"payment-{sent.id}", await self._suggestions(line))

    async def test_nothing_plausible_returns_nothing(self):
        await self._payment(self.ava, 123.45)
        line = await self._line(98765.0, contact=self.aurora, description="Unrelated")
        suggestions = await self._suggestions(line)
        self.assertFalse([s for s in suggestions.values() if s["contact_id"] != self.aurora.id])


class TestDocumentCandidates(ReconciliationCandidatesBase):
    async def test_open_invoice_of_the_contact_is_offered_and_bills_are_not(self):
        invoice = await self._document(self.aurora, 1500.0)
        bill = await self._document(self.vendor, 1500.0, type="Vendor Bill")
        line = await self._line(invoice.total_due, contact=self.aurora)

        suggestions = await self._suggestions(line)

        self.assertIn(f"document-{invoice.id}", suggestions)
        self.assertEqual(suggestions[f"document-{invoice.id}"]["kind"], "Document")
        self.assertNotIn(f"document-{bill.id}", suggestions, "a deposit cannot settle a bill")

    async def test_bill_is_offered_for_a_withdrawal_by_its_reference(self):
        bill = await self._document(self.vendor, 420.0, type="Vendor Bill", reference="VINV-88231")
        line = await self._line(-1000.0, description="Payment VINV-88231")
        self.assertIn(f"document-{bill.id}", await self._suggestions(line))

    async def test_matching_an_invoice_records_its_payment_and_matches_the_line(self):
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._document(self.aurora, 2000.0)
        line = await self._line(invoice.total_due, contact=self.aurora)

        recon = await get_model("BankReconciliationData").new({"company": self.company.id})
        await recon.action_match(statement_line_id=line.id, document_id=invoice.id)

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")
        line = await get_model("BankStatementLine").filter(id=line.id).prefetch_related("payment").first()
        self.assertEqual(line.status, "Matched")
        self.assertEqual(line.payment.financial_document_id, invoice.id)
        self.assertEqual(line.payment.journal_id, self.bank_journal.id)
        self.assertEqual(line.payment.date, line.date)

    async def test_a_part_payment_leaves_the_rest_open(self):
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._document(self.aurora, 2000.0)
        line = await self._line(500.0, contact=self.aurora)

        recon = await get_model("BankReconciliationData").new({"company": self.company.id})
        await recon.action_match(statement_line_id=line.id, document_id=invoice.id)

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Partially Paid")
        self.assertAlmostEqual(float(invoice.total_due), float(invoice.total_amount) - 500.0, places=2)

    async def test_a_withdrawal_cannot_settle_an_invoice(self):
        invoice = await self._document(self.aurora, 300.0)
        line = await self._line(-300.0, contact=self.aurora)
        recon = await get_model("BankReconciliationData").new({"company": self.company.id})
        with self.assertRaises(UserError):
            await recon.action_match(statement_line_id=line.id, document_id=invoice.id)
