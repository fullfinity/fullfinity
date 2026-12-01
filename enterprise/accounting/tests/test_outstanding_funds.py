# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Outstanding (undeposited) funds + enterprise bank reconciliation cycle.

Covers the in-transit clearing flow:
- A payment posts its cash side to the Outstanding account (not Bank) when the
  company enables `use_outstanding_accounts`.
- Bank reconciliation posts the second leg (Outstanding -> Bank) and books any
  bank-charge / FX difference, draining the clearing account to zero.
- Unmatch reverses the clearing entry.
- With the flow OFF, payments hit Bank directly and matching is informational.
- Multi-currency statement-line categorization converts to company currency.
"""

from datetime import date, timedelta
import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.utils import is_zero


class OutstandingFundsBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")
        CompanyConfig = get_model("CompanyConfig")

        cls.usd = await Currency.filter(name__eq="USD").first() or await Currency.filter().first()
        cls.eur = await Currency.filter(name__eq="EUR").include_archived().first()

        cls.company = await Company.create(name="Outstanding Funds Co", currency=cls.usd.id)

        if cls.eur:
            await CurrencyRate.create(currency=cls.eur.id, company=cls.company.id, date=date.today(), rate=1.10)

        # Accounts
        cls.receivable = await Account.create(name="AR-OF", code="1100-OF", type="Receivable", reconcile=True)
        cls.payable = await Account.create(name="AP-OF", code="2000-OF", type="Payable", reconcile=True)
        cls.income = await Account.create(name="Income-OF", code="4000-OF", type="Income")
        cls.bank = await Account.create(name="Bank-OF", code="1000-OF", type="Bank and Cash", reconcile=True)
        cls.out_receipts = await Account.create(
            name="Outstanding Receipts-OF", code="1101-OF", type="Current Assets", reconcile=True
        )
        cls.out_payments = await Account.create(
            name="Outstanding Payments-OF", code="1102-OF", type="Current Assets", reconcile=True
        )
        cls.bank_charges = await Account.create(name="Bank Charges-OF", code="6200-OF", type="Expense")
        cls.expense = await Account.create(name="Expense-OF", code="6300-OF", type="Expense")

        u = str(uuid.uuid4())[:8]
        cls.sale_seq = await Sequence.create(identifier=f"of_inv_{u}", prefix="OF-INV-", size=4, next_number=1)
        cls.rev_seq = await Sequence.create(identifier=f"of_rev_{u}", prefix="OF-REV-", size=4, next_number=1)
        cls.bank_seq = await Sequence.create(identifier=f"of_bnk_{u}", prefix="OF-BNK-", size=4, next_number=1)
        cls.pur_seq = await Sequence.create(identifier=f"of_bill_{u}", prefix="OF-BILL-", size=4, next_number=1)

        cls.sale_journal = await Journal.create(
            name="Sale-OF", type="Sale", default_account=cls.receivable.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=cls.sale_seq.id, reversal_numbering_sequence=cls.rev_seq.id,
        )
        cls.purchase_journal = await Journal.create(
            name="Purchase-OF", type="Purchase", default_account=cls.payable.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=cls.pur_seq.id, reversal_numbering_sequence=cls.rev_seq.id,
        )
        cls.bank_journal = await Journal.create(
            name="Bank-OF", type="Bank", default_account=cls.bank.id,
            payment_debit_account=cls.out_receipts.id, payment_credit_account=cls.out_payments.id,
            company=cls.company.id, currency=cls.usd.id, numbering_sequence=cls.bank_seq.id,
        )

        cls.customer = await Contact.create(name="OF Customer", is_customer=True)

        # Enable the outstanding-funds flow for this company.
        await CompanyConfig.set_value("use_outstanding_accounts", True, cls.company.id)
        await get_model("AccountRoleMapping").set_account(
            "bank_charges", cls.bank_charges.id, cls.company.id
        )

    @classmethod
    async def _posted_invoice(cls, amount=1000.0):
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

    async def _pay_via_wizard(self, invoice, amount):
        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new({
            "financial_document": invoice.id, "amount": amount, "date": date.today(),
            "journal": self.bank_journal.id, "currency": self.usd.id, "invoice_number": invoice.number,
            "amount_due": amount, "invoice_total": invoice.total_amount,
        })
        await wizard.action_confirm()

    async def _lines(self, entry, account):
        await entry.fetch_related("lines", "lines__account")
        return [l for l in entry.lines if l.account and l.account.id == account.id]


class TestOutstandingFundsPosting(OutstandingFundsBase):
    async def test_wizard_payment_lands_in_outstanding_not_bank(self):
        """With the flow on, a wizard payment debits Outstanding Receipts (not Bank)
        and credits AR; the invoice is fully paid."""
        FinancialDocument = get_model("FinancialDocument")
        Payment = get_model("Payment")
        inv = await self._posted_invoice(1000.0)
        due = inv.total_due
        await self._pay_via_wizard(inv, due)

        inv = await FinancialDocument.filter(id=inv.id).first()
        self.assertEqual(inv.payment_status, "Paid")

        payment = await Payment.filter(company=self.company.id).order_by("id DESC").prefetch_related("entry").first()
        out_lines = await self._lines(payment.entry, self.out_receipts)
        bank_lines = await self._lines(payment.entry, self.bank)
        self.assertTrue(out_lines, "cash side should hit Outstanding Receipts")
        self.assertAlmostEqual(out_lines[0].debit, due, places=2)
        self.assertFalse(bank_lines, "Bank should not move until reconciliation")


class TestBankReconciliationClearing(OutstandingFundsBase):
    async def _make_payment(self, amount=1000.0):
        Payment = get_model("Payment")
        inv = await self._posted_invoice(amount)
        await self._pay_via_wizard(inv, inv.total_due)
        return await Payment.filter(company=self.company.id).order_by("id DESC").prefetch_related("entry").first()

    async def _statement_line(self, amount, payment=None):
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")
        stmt = await BankStatement.create(
            name=f"BS-{uuid.uuid4().hex[:6]}", journal=self.bank_journal.id, company=self.company.id,
            currency=self.usd.id, date_from=date.today(), date_to=date.today(), opening_balance=0.0,
        )
        return await BankStatementLine.create(
            statement=stmt.id, date=date.today(), description="Deposit", amount=amount,
            currency=self.usd.id, company=self.company.id,
        )

    async def test_match_clears_outstanding_to_bank(self):
        """Matching a statement line to the payment posts Dr Bank / Cr Outstanding
        and drains the outstanding residual to zero."""
        JournalEntryLine = get_model("JournalEntryLine")
        payment = await self._make_payment(1000.0)
        line = await self._statement_line(1000.0)

        await line.match_to_payment(payment.id)

        # Clearing entry posted on the statement line.
        line = await get_model("BankStatementLine").filter(id=line.id).prefetch_related("entry").first()
        self.assertIsNotNone(line.entry)
        bank_lines = await self._lines(line.entry, self.bank)
        out_lines = await self._lines(line.entry, self.out_receipts)
        self.assertAlmostEqual(bank_lines[0].debit, 1000.0, places=2)
        self.assertAlmostEqual(out_lines[0].credit, 1000.0, places=2)

        # Outstanding Receipts nets to zero across both entries.
        residual = (await JournalEntryLine.filter(
            account=self.out_receipts.id, entry__state="Posted"
        ).sum("amount_residual")) or 0
        self.assertTrue(is_zero(residual), f"outstanding residual should be zero, got {residual}")

    async def test_match_with_bank_fee_difference(self):
        """When the deposit is short of the payment (bank charge), the difference is
        booked to the bank-charges account and the entry balances."""
        payment = await self._make_payment(1000.0)
        line = await self._statement_line(980.0)  # $20 bank charge withheld

        await line.match_to_payment(payment.id)

        line = await get_model("BankStatementLine").filter(id=line.id).prefetch_related("entry").first()
        bank_lines = await self._lines(line.entry, self.bank)
        out_lines = await self._lines(line.entry, self.out_receipts)
        fee_lines = await self._lines(line.entry, self.bank_charges)
        self.assertAlmostEqual(bank_lines[0].debit, 980.0, places=2)
        self.assertAlmostEqual(out_lines[0].credit, 1000.0, places=2)
        self.assertAlmostEqual(fee_lines[0].debit, 20.0, places=2)

    async def test_unmatch_reverses_clearing(self):
        """Unmatching cancels the clearing entry and reopens the outstanding line."""
        JournalEntryLine = get_model("JournalEntryLine")
        payment = await self._make_payment(500.0)
        line = await self._statement_line(500.0)
        await line.match_to_payment(payment.id)

        line = await get_model("BankStatementLine").filter(id=line.id).first()
        await line.action_unmatch()

        line = await get_model("BankStatementLine").filter(id=line.id).first()
        self.assertEqual(line.status, "Unmatched")
        self.assertIsNone(line.payment)
        # Outstanding residual is reopened (non-zero again).
        residual = (await JournalEntryLine.filter(
            account=self.out_receipts.id, entry__state="Posted"
        ).sum("amount_residual")) or 0
        self.assertFalse(is_zero(residual), "outstanding residual should reopen after unmatch")


class TestCategorizationMultiCurrency(OutstandingFundsBase):
    async def test_foreign_currency_categorization_converts_to_company_currency(self):
        """A statement line in a foreign currency, categorized directly, posts the
        company-currency amount to debit/credit and carries the foreign amount on
        amount_currency."""
        if not self.eur:
            self.skipTest("no EUR currency fixture")
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")

        stmt = await BankStatement.create(
            name=f"BS-FX-{uuid.uuid4().hex[:6]}", journal=self.bank_journal.id, company=self.company.id,
            currency=self.eur.id, date_from=date.today(), date_to=date.today(), opening_balance=0.0,
        )
        line = await BankStatementLine.create(
            statement=stmt.id, date=date.today(), description="EUR fee", amount=-100.0,
            account=self.expense.id, currency=self.eur.id, company=self.company.id,
        )
        await line.action_post()

        line = await BankStatementLine.filter(id=line.id).prefetch_related("entry").first()
        exp_lines = await self._lines(line.entry, self.expense)
        bank_lines = await self._lines(line.entry, self.bank)
        # 100 EUR * 1.10 = 110 USD (company currency) on debit/credit.
        self.assertAlmostEqual(exp_lines[0].debit, 110.0, places=2)
        self.assertAlmostEqual(bank_lines[0].credit, 110.0, places=2)
        # Foreign amount preserved on amount_currency.
        self.assertAlmostEqual(abs(exp_lines[0].amount_currency or 0), 100.0, places=2)


class TestFlowOffFlagOnly(TestCase):
    """With the outstanding-funds flow OFF, payments hit Bank directly and matching
    a statement line to a payment posts no clearing entry (informational only)."""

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
        cls.company = await Company.create(name="Flow Off Co", currency=cls.usd.id)

        cls.receivable = await Account.create(name="AR-OFF", code="1100-OFF", type="Receivable", reconcile=True)
        cls.income = await Account.create(name="Inc-OFF", code="4000-OFF", type="Income")
        cls.bank = await Account.create(name="Bank-OFF", code="1000-OFF", type="Bank and Cash", reconcile=True)
        cls.out_receipts = await Account.create(
            name="OR-OFF", code="1101-OFF", type="Current Assets", reconcile=True
        )

        u = str(uuid.uuid4())[:8]
        cls.sale_seq = await Sequence.create(identifier=f"off_inv_{u}", prefix="OFF-INV-", size=4, next_number=1)
        cls.rev_seq = await Sequence.create(identifier=f"off_rev_{u}", prefix="OFF-REV-", size=4, next_number=1)
        cls.bank_seq = await Sequence.create(identifier=f"off_bnk_{u}", prefix="OFF-BNK-", size=4, next_number=1)

        cls.sale_journal = await Journal.create(
            name="Sale-OFF", type="Sale", default_account=cls.receivable.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=cls.sale_seq.id, reversal_numbering_sequence=cls.rev_seq.id,
        )
        cls.bank_journal = await Journal.create(
            name="Bank-OFF", type="Bank", default_account=cls.bank.id,
            payment_debit_account=cls.out_receipts.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=cls.bank_seq.id,
        )
        cls.customer = await Contact.create(name="OFF Customer", is_customer=True)
        # Note: use_outstanding_accounts is left OFF (default) for this company.

    async def test_payment_hits_bank_and_match_is_flag_only(self):
        FinancialDocument = get_model("FinancialDocument")
        Payment = get_model("Payment")
        RecordPaymentWizard = get_model("RecordPaymentWizard")
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")

        inv = await FinancialDocument.create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company.id, currency=self.usd.id, date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        await inv.update(lines=[["create", {"description": "Item", "quantity": 1.0, "unit_price": 300.0,
                                       "account": self.income.id}]])
        await inv.post()
        inv = await FinancialDocument.filter(id=inv.id).first()

        wizard = await RecordPaymentWizard.new({
            "financial_document": inv.id, "amount": inv.total_due, "date": date.today(),
            "journal": self.bank_journal.id, "currency": self.usd.id, "invoice_number": inv.number,
            "amount_due": inv.total_due, "invoice_total": inv.total_amount,
        })
        await wizard.action_confirm()

        payment = await Payment.filter(company=self.company.id).order_by("id DESC").prefetch_related(
            "entry", "entry__lines", "entry__lines__account"
        ).first()
        # Cash side hit Bank directly (flow off).
        bank_debits = [l for l in payment.entry.lines if l.account and l.account.id == self.bank.id and (l.debit or 0) > 0]
        self.assertTrue(bank_debits, "payment should debit Bank directly when flow is off")

        stmt = await BankStatement.create(
            name=f"BS-OFF-{uuid.uuid4().hex[:6]}", journal=self.bank_journal.id, company=self.company.id,
            currency=self.usd.id, date_from=date.today(), date_to=date.today(), opening_balance=0.0,
        )
        line = await BankStatementLine.create(
            statement=stmt.id, date=date.today(), description="Deposit", amount=300.0,
            currency=self.usd.id, company=self.company.id,
        )
        await line.match_to_payment(payment.id)
        line = await BankStatementLine.filter(id=line.id).first()
        self.assertEqual(line.status, "Matched")
        self.assertIsNone(line.entry, "no clearing entry should be posted when flow is off")


class TestStatementMatchIsChecked(OutstandingFundsBase):
    """The candidate list on screen is a suggestion; the server is what refuses a payment
    that cannot be this statement line's bank movement."""

    async def _payment(self, amount=500.0):
        Payment = get_model("Payment")
        inv = await self._posted_invoice(amount)
        await self._pay_via_wizard(inv, inv.total_due)
        return await Payment.filter(company=self.company.id).order_by("id DESC").first()

    async def _line(self, amount, journal=None):
        BankStatement = get_model("BankStatement")
        stmt = await BankStatement.create(
            name=f"BS-{uuid.uuid4().hex[:6]}", journal=(journal or self.bank_journal).id,
            company=self.company.id, currency=self.usd.id, date_from=date.today(),
            date_to=date.today(), opening_balance=0.0,
        )
        return await get_model("BankStatementLine").create(
            statement=stmt.id, date=date.today(), description="Movement", amount=amount,
            currency=self.usd.id, company=self.company.id,
        )

    async def _bank_residual(self):
        total = await get_model("JournalEntryLine").filter(
            account=self.bank.id, entry__state="Posted"
        ).sum("debit")
        return float(total or 0.0)

    async def test_a_payment_matches_one_statement_line_only(self):
        payment = await self._payment(300.0)
        first, second = await self._line(300.0), await self._line(300.0)
        await first.match_to_payment(payment.id)
        bank_after_first = await self._bank_residual()
        with self.assertRaises(UserError):
            await second.match_to_payment(payment.id)
        # Through the workbench too.
        recon = await get_model("BankReconciliationData").new({"journal": self.bank_journal.id})
        with self.assertRaises(UserError):
            await recon.action_match(statement_line_id=second.id, payment_id=payment.id)
        self.assertAlmostEqual(await self._bank_residual(), bank_after_first, places=2)

    async def test_a_withdrawal_cannot_match_a_receipt(self):
        payment = await self._payment(500.0)
        withdrawal = await self._line(-500.0)
        with self.assertRaises(UserError):
            await withdrawal.match_to_payment(payment.id)
        self.assertAlmostEqual(await self._bank_residual(), 0.0, places=2)

    async def test_a_payment_through_another_bank_cannot_match(self):
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        seq = await Sequence.create(
            identifier=f"of_bnk2_{uuid.uuid4().hex[:6]}", prefix="OF-BNK2-", size=4, next_number=1
        )
        other_bank = await Journal.create(
            name="Other Bank-OF", type="Bank", default_account=self.bank.id, company=self.company.id,
            currency=self.usd.id, numbering_sequence=seq.id,
        )
        payment = await self._payment(200.0)
        line = await self._line(200.0, journal=other_bank)
        with self.assertRaises(UserError):
            await line.match_to_payment(payment.id)

    async def test_categorized_line_posts_through_post(self):
        """Created Posted, the entry skipped the balance check and never got a number."""
        line = await self._line(-150.0)
        await line.update(account=self.expense.id)
        await line.action_post()
        line = await get_model("BankStatementLine").filter(id=line.id).prefetch_related("entry").first()
        self.assertEqual(line.entry.state, "Posted")
        self.assertTrue(line.entry.number)
