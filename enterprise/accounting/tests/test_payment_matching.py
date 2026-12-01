# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Payment Matching workbench (PaymentMatchingData).

Reconciles a contact's open Receivable items — invoices (debit) against payments /
credit notes (credit) — on the control account, with partial allocation, optional
write-off, and auto-match.
"""

from datetime import date, timedelta
import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.utils import is_zero


class PaymentMatchingBase(TestCase):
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
        cls.company = await Company.create(name="Payment Matching Co", currency=cls.usd.id)

        # Use the seeded control account so a standalone payment (which resolves AR by
        # identifier) lands on the same account as invoices, making them matchable.
        cls.receivable = await Account.filter(identifier="accounts_receivable").first()
        cls.income = await Account.create(name="Income-PM", code="4000-PM", type="Income")
        cls.bank = await Account.create(name="Bank-PM", code="1000-PM", type="Bank and Cash", reconcile=True)
        cls.write_off = await Account.create(name="Bad Debt-PM", code="6600-PM", type="Expense")

        u = str(uuid.uuid4())[:8]
        cls.sale_seq = await Sequence.create(identifier=f"pm_inv_{u}", prefix="PM-INV-", size=4, next_number=1)
        cls.rev_seq = await Sequence.create(identifier=f"pm_rev_{u}", prefix="PM-REV-", size=4, next_number=1)
        cls.bank_seq = await Sequence.create(identifier=f"pm_bnk_{u}", prefix="PM-BNK-", size=4, next_number=1)

        cls.sale_journal = await Journal.create(
            name="Sale-PM", type="Sale", default_account=cls.receivable.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=cls.sale_seq.id, reversal_numbering_sequence=cls.rev_seq.id,
        )
        cls.bank_journal = await Journal.create(
            name="Bank-PM", type="Bank", default_account=cls.bank.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=cls.bank_seq.id,
        )
        cls.customer = await Contact.create(name="PM Customer", is_customer=True)

    @classmethod
    async def _open_invoice(cls, amount):
        FinancialDocument = get_model("FinancialDocument")
        inv = await FinancialDocument.create(
            type="Customer Invoice", contact=cls.customer.id, journal=cls.sale_journal.id,
            company=cls.company.id, currency=cls.usd.id, date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        await inv.update(lines=[["create", {"description": "Item", "quantity": 1.0, "unit_price": amount,
                                       "account": cls.income.id}]])
        await inv.post()
        return await FinancialDocument.filter(id=inv.id).first()

    @classmethod
    async def _open_payment(cls, amount):
        """Standalone customer payment — credits the receivable control account."""
        Payment = get_model("Payment")
        p = await Payment.create(
            type="Receive", date=date.today(), contact=cls.customer.id, journal=cls.bank_journal.id,
            company=cls.company.id, total_amount=amount, currency=cls.usd.id,
        )
        await p.post()
        return await Payment.filter(id=p.id).first()

    async def _ar_line_id(self, doc):
        await doc.fetch_related("entry", "entry__lines", "entry__lines__account")
        line = next(l for l in doc.entry.lines if l.account and l.account.type == "Receivable")
        return line.id

    async def _matcher(self):
        return await get_model("PaymentMatchingData").new({"contact": self.customer.id, "company": self.company.id})


class TestPaymentMatchingData(PaymentMatchingBase):
    async def test_get_data_lists_open_items(self):
        inv = await self._open_invoice(1000.0)
        pay = await self._open_payment(400.0)
        pm = await self._matcher()
        data = await pm.action_get_data()

        inv_ar = await self._ar_line_id(inv)
        pay_ar = await self._ar_line_id(pay)
        self.assertIn(inv_ar, [d["id"] for d in data["debits"]])
        self.assertIn(pay_ar, [c["id"] for c in data["credits"]])
        self.assertAlmostEqual(data["summary"]["debit_total"], 1000.0, places=2)
        self.assertAlmostEqual(data["summary"]["credit_total"], 400.0, places=2)
        self.assertAlmostEqual(data["summary"]["difference"], 600.0, places=2)

    async def test_full_match_closes_invoice(self):
        FinancialDocument = get_model("FinancialDocument")
        inv = await self._open_invoice(500.0)
        pay = await self._open_payment(500.0)
        inv_ar = await self._ar_line_id(inv)
        pay_ar = await self._ar_line_id(pay)

        pm = await self._matcher()
        result = await pm.action_match(debit_line_ids=[inv_ar], credit_line_ids=[pay_ar])
        self.assertAlmostEqual(result["matched"], 500.0, places=2)

        inv = await FinancialDocument.filter(id=inv.id).first()
        self.assertEqual(inv.payment_status, "Paid")
        self.assertTrue(is_zero(inv.total_due or 0))

    async def test_partial_match_leaves_balance(self):
        FinancialDocument = get_model("FinancialDocument")
        inv = await self._open_invoice(1000.0)
        pay = await self._open_payment(400.0)
        inv_ar = await self._ar_line_id(inv)
        pay_ar = await self._ar_line_id(pay)

        pm = await self._matcher()
        await pm.action_match(debit_line_ids=[inv_ar], credit_line_ids=[pay_ar])

        inv = await FinancialDocument.filter(id=inv.id).first()
        self.assertEqual(inv.payment_status, "Partially Paid")
        self.assertAlmostEqual(inv.total_due, 600.0, places=2)

    async def test_write_off_closes_shortfall(self):
        FinancialDocument = get_model("FinancialDocument")
        JournalEntryLine = get_model("JournalEntryLine")
        inv = await self._open_invoice(1000.0)
        pay = await self._open_payment(950.0)
        inv_ar = await self._ar_line_id(inv)
        pay_ar = await self._ar_line_id(pay)

        pm = await self._matcher()
        await pm.action_match(
            debit_line_ids=[inv_ar], credit_line_ids=[pay_ar], write_off_account_id=self.write_off.id
        )

        inv = await FinancialDocument.filter(id=inv.id).first()
        self.assertEqual(inv.payment_status, "Paid")
        # $50 shortfall booked to the write-off account.
        wo_debit = float((await JournalEntryLine.filter(account=self.write_off.id, entry__state="Posted").sum("debit")) or 0)
        self.assertAlmostEqual(wo_debit, 50.0, places=2)

    async def test_auto_match_reconciles_all(self):
        FinancialDocument = get_model("FinancialDocument")
        inv1 = await self._open_invoice(600.0)
        inv2 = await self._open_invoice(400.0)
        await self._open_payment(1000.0)

        pm = await self._matcher()
        result = await pm.action_auto_match()
        self.assertAlmostEqual(result["matched"], 1000.0, places=2)

        inv1 = await FinancialDocument.filter(id=inv1.id).first()
        inv2 = await FinancialDocument.filter(id=inv2.id).first()
        self.assertEqual(inv1.payment_status, "Paid")
        self.assertEqual(inv2.payment_status, "Paid")


class TestPaymentMatchingSettlesOnOneAccount(PaymentMatchingBase):
    """A receivable and a payable for the same contact are two balances, not a match —
    and the line ids the workbench sends are the client's, so the server checks them."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Account = get_model("Account")
        cls.payable = await Account.filter(identifier="accounts_payable").first()
        cls.expense = await Account.create(name="Expense-PM", code="5000-PM", type="Expense")
        u = str(uuid.uuid4())[:8]
        bill_seq = await Sequence.create(identifier=f"pm_bill_{u}", prefix="PM-BILL-", size=4, next_number=1)
        cls.purchase_journal = await Journal.create(
            name="Purchase-PM", type="Purchase", default_account=cls.payable.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=bill_seq.id, reversal_numbering_sequence=cls.rev_seq.id,
        )

    async def _open_bill(self, amount):
        FinancialDocument = get_model("FinancialDocument")
        bill = await FinancialDocument.create(
            type="Vendor Bill", contact=self.customer.id, journal=self.purchase_journal.id,
            company=self.company.id, currency=self.usd.id, date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        await bill.update(lines=[["create", {"description": "Service", "quantity": 1.0, "unit_price": amount,
                                        "account": self.expense.id}]])
        await bill.post()
        return await FinancialDocument.filter(id=bill.id).first()

    async def _control_line_id(self, doc):
        await doc.fetch_related("entry", "entry__lines", "entry__lines__account")
        return next(l.id for l in doc.entry.lines if l.account and l.account.type in ("Receivable", "Payable"))

    async def test_auto_match_does_not_pair_an_invoice_with_a_bill(self):
        FinancialDocument = get_model("FinancialDocument")
        inv = await self._open_invoice(100.0)
        bill = await self._open_bill(100.0)
        pm = await self._matcher()
        result = await pm.action_auto_match()
        self.assertAlmostEqual(result["matched"], 0.0, places=2)
        self.assertEqual((await FinancialDocument.filter(id=inv.id).first()).payment_status, "Unpaid")
        self.assertEqual((await FinancialDocument.filter(id=bill.id).first()).payment_status, "Unpaid")

    async def test_manual_match_across_accounts_is_refused(self):
        inv = await self._open_invoice(100.0)
        bill = await self._open_bill(100.0)
        pm = await self._matcher()
        with self.assertRaises(UserError):
            await pm.action_match(
                debit_line_ids=[await self._control_line_id(inv)],
                credit_line_ids=[await self._control_line_id(bill)],
            )

    async def test_ids_are_checked_against_the_contacts_open_items(self):
        inv = await self._open_invoice(100.0)
        pay = await self._open_payment(100.0)
        inv_line, pay_line = await self._ar_line_id(inv), await self._ar_line_id(pay)
        pm = await self._matcher()
        # Sides swapped: a credit sent as a debit.
        with self.assertRaises(UserError):
            await pm.action_match(debit_line_ids=[pay_line], credit_line_ids=[inv_line])
        # Another contact's items.
        stranger = await get_model("Contact").create(name="PM Stranger")
        other = await get_model("PaymentMatchingData").new({"contact": stranger.id, "company": self.company.id})
        with self.assertRaises(UserError):
            await other.action_match(debit_line_ids=[inv_line], credit_line_ids=[pay_line])
