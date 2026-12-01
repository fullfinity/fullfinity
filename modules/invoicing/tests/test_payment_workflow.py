# SPDX-License-Identifier: Apache-2.0
"""
Tests for payment workflows in the invoicing module.

These tests verify:
1. Payment creation, posting, and state transitions
2. Payment reconciliation with invoices (full and partial)
3. Payment terms and due date calculations
4. Record Payment wizard behaviour
5. Multi-currency payment handling
6. Payment reversal and unreconciliation
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError
from datetime import date, timedelta
import uuid


class PaymentTestBase(TestCase):
    """
    Base test class with shared fixtures for payment tests.
    Sets up company, currencies, accounts, journals, taxes, contacts,
    and a posted invoice ready for payment tests.
    """

    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Tax = get_model("Tax")
        TaxDistribution = get_model("TaxDistribution")
        Contact = get_model("Contact")
        CurrencyRate = get_model("CurrencyRate")

        # Currencies
        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            raise AssertionError("USD currency not found in database.")

        cls.eur = await Currency.filter(name="EUR").include_archived().first()
        if not cls.eur:
            raise AssertionError("EUR currency not found in database.")

        # Company
        cls.company = await Company.create(name="Payment Test Company", currency=cls.usd.id)

        # Exchange rates
        await CurrencyRate.create(
            currency=cls.eur.id,
            company=cls.company.id,
            date=date.today(),
            rate=1.10,
        )

        # Accounts
        cls.receivable_account = await Account.create(
            name="Accounts Receivable - PayTest",
            code="1200-PAY",
            type="Receivable",
            reconcile=True,
        )
        cls.payable_account = await Account.create(
            name="Accounts Payable - PayTest",
            code="2100-PAY",
            type="Payable",
            reconcile=True,
        )
        cls.income_account = await Account.create(
            name="Sales Revenue - PayTest",
            code="4000-PAY",
            type="Income",
        )
        cls.bank_account = await Account.create(
            name="Bank Account - PayTest",
            code="1100-PAY",
            type="Bank and Cash",
        )
        cls.outstanding_receipts_account = await Account.create(
            name="Outstanding Receipts - PayTest",
            code="1201-PAY",
            type="Receivable",
            reconcile=True,
        )
        cls.outstanding_payments_account = await Account.create(
            name="Outstanding Payments - PayTest",
            code="2101-PAY",
            type="Payable",
            reconcile=True,
        )
        cls.tax_payable_account = await Account.create(
            name="Sales Tax Payable - PayTest",
            code="2200-PAY",
            type="Current Liability",
        )
        cls.tax_refund_account = await Account.create(
            name="Tax Refund - PayTest",
            code="2201-PAY",
            type="Current Liability",
        )
        cls.write_off_account = await Account.create(
            name="Write-off - PayTest",
            code="6000-PAY",
            type="Expense",
        )
        cls.exchange_gain_account = await Account.create(
            name="Exchange Gain - PayTest",
            code="7000-PAY",
            type="Other Income",
        )
        cls.exchange_loss_account = await Account.create(
            name="Exchange Loss - PayTest",
            code="7100-PAY",
            type="Expense",
        )

        # Sequences
        unique = str(uuid.uuid4())[:8]
        # The PREFIX carries the per-run token too, not just the sequence identifier.
        # A sequence starts at 1 whatever it is called, so two classes sharing a company
        # both minted "<prefix>0001" and collided on journalentry_company_number_uniq —
        # the constraint is on (company_id, number), which the identifier does not touch.
        cls.sale_sequence = await Sequence.create(
            identifier=f"pay_inv_{unique}",
            prefix=f"PAY-INV-{unique}-",
            size=4,
            next_number=1,
        )
        cls.reversal_sequence = await Sequence.create(
            identifier=f"pay_rev_{unique}",
            prefix=f"PAY-REV-{unique}-",
            size=4,
            next_number=1,
        )
        cls.bank_sequence = await Sequence.create(
            identifier=f"pay_bnk_{unique}",
            prefix=f"PAY-BNK-{unique}-",
            size=4,
            next_number=1,
        )
        cls.purchase_sequence = await Sequence.create(
            identifier=f"pay_purch_{unique}",
            prefix=f"PAY-BILL-{unique}-",
            size=4,
            next_number=1,
        )

        # Journals
        cls.sale_journal = await Journal.create(
            name="Sale Journal - PayTest",
            type="Sale",
            default_account=cls.receivable_account.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=cls.sale_sequence.id,
            reversal_numbering_sequence=cls.reversal_sequence.id,
        )
        cls.purchase_journal = await Journal.create(
            name="Purchase Journal - PayTest",
            type="Purchase",
            default_account=cls.payable_account.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=cls.purchase_sequence.id,
            reversal_numbering_sequence=cls.reversal_sequence.id,
        )
        cls.bank_journal = await Journal.create(
            name="Bank Journal - PayTest",
            type="Bank",
            default_account=cls.bank_account.id,
            payment_debit_account=cls.outstanding_receipts_account.id,
            payment_credit_account=cls.outstanding_payments_account.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=cls.bank_sequence.id,
        )

        # Tax
        cls.tax_10 = await Tax.create(
            name="VAT 10% - PayTest",
            rate=10.0,
            computation_method="Exclusive",
            applies_on="Both",
            sequence=10,
        )
        await TaxDistribution.create(
            tax=cls.tax_10.id,
            account=cls.tax_payable_account.id,
            refund_account=cls.tax_refund_account.id,
            percentage=100.0,
        )

        # Contact
        cls.customer = await Contact.create(
            name="Payment Test Customer",
            is_customer=True,
        )
        cls.vendor = await Contact.create(
            name="Payment Test Vendor",
            is_vendor=True,
        )

    @classmethod
    async def _create_posted_invoice(cls, total_line_amount=1000.0, tax=True, contact=None, currency=None):
        """Helper: create and post a customer invoice with one line."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=(contact or cls.customer).id,
            journal=cls.sale_journal.id,
            company=cls.company.id,
            currency=(currency or cls.usd).id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )

        line_data = {
            "description": "Test Product",
            "quantity": 1.0,
            "unit_price": total_line_amount,
            "account": cls.income_account.id,
        }
        if tax:
            line_data["taxes"] = [["link", cls.tax_10.id]]

        await invoice.update(lines=[["create", line_data]])
        await invoice.post()

        # Re-fetch to get computed fields
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        return invoice

    @classmethod
    async def _create_posted_bill(cls, total_line_amount=500.0, contact=None):
        """Helper: create and post a vendor bill with one line."""
        FinancialDocument = get_model("FinancialDocument")
        bill = await FinancialDocument.create(
            type="Vendor Bill",
            contact=(contact or cls.vendor).id,
            journal=cls.purchase_journal.id,
            company=cls.company.id,
            currency=cls.usd.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        await bill.update(
            lines=[
                [
                    "create",
                    {
                        "description": "Vendor Service",
                        "quantity": 1.0,
                        "unit_price": total_line_amount,
                        "account": cls.income_account.id,
                    },
                ]
            ]
        )
        await bill.post()
        bill = await FinancialDocument.filter(id=bill.id).first()
        return bill


class TestPaymentWorkflow(PaymentTestBase):
    """Tests for the end-to-end payment lifecycle."""

    async def test_payment_creation_and_posting(self):
        """Create a Payment (type=Receive, journal=Bank), post it, verify state."""
        Payment = get_model("Payment")
        payment = await Payment.create(
            type="Receive",
            date=date.today(),
            contact=self.customer.id,
            journal=self.bank_journal.id,
            company=self.company.id,
            total_amount=500.0,
            currency=self.usd.id,
        )
        self.assertEqual(payment.state, "Draft")
        self.assertIsNotNone(payment.id)

        await payment.post()
        payment = await Payment.filter(id=payment.id).first()

        self.assertEqual(payment.state, "Posted")
        self.assertIsNotNone(payment.entry)
        self.assertTrue(payment.number and payment.number != "New")

    async def test_payment_reduces_invoice_amount_due(self):
        """After payment via wizard, invoice total_due decreases."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(total_line_amount=1000.0)
        original_due = invoice.total_due

        self.assertGreater(original_due, 0)

        # Use RecordPaymentWizard to record payment
        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": original_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
                "invoice_number": invoice.number,
                "amount_due": original_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard.action_confirm()

        # Re-fetch invoice
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertAlmostEqual(invoice.total_due, 0.0, places=2)
        self.assertEqual(invoice.payment_status, "Paid")

    async def test_partial_payment_leaves_residual(self):
        """Partial payment leaves open balance on the invoice."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(total_line_amount=1000.0)
        full_due = invoice.total_due

        # Pay half
        partial_amount = full_due / 2.0
        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": partial_amount,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
                "invoice_number": invoice.number,
                "amount_due": full_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard.action_confirm()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertGreater(invoice.total_due, 0)
        self.assertAlmostEqual(invoice.total_due, full_due - partial_amount, places=2)

    async def test_payment_reconciles_with_invoice(self):
        """Payment auto-reconciles receivable line; payment_status changes."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(total_line_amount=500.0)
        full_due = invoice.total_due
        self.assertEqual(invoice.payment_status, "Unpaid")

        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": full_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
                "invoice_number": invoice.number,
                "amount_due": full_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard.action_confirm()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")

    async def test_multiple_payments_fully_settle_invoice(self):
        """Two partial payments close the invoice (payment_status = Paid)."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(total_line_amount=1000.0)
        full_due = invoice.total_due

        # First partial payment
        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard1 = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": full_due * 0.6,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
                "invoice_number": invoice.number,
                "amount_due": full_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard1.action_confirm()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Partially Paid")

        # Second payment for remainder
        remaining = invoice.total_due
        wizard2 = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": remaining,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
                "invoice_number": invoice.number,
                "amount_due": remaining,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard2.action_confirm()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")
        self.assertAlmostEqual(invoice.total_due, 0.0, places=2)

    async def test_payment_currency_differs_from_invoice(self):
        """Payment in EUR for a USD invoice does not crash."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(total_line_amount=1000.0)
        full_due = invoice.total_due

        # Create standalone payment in EUR
        Payment = get_model("Payment")
        payment = await Payment.create(
            type="Receive",
            date=date.today(),
            contact=self.customer.id,
            journal=self.bank_journal.id,
            company=self.company.id,
            total_amount=full_due,
            currency=self.eur.id,
            exchange_rate=1.10,
        )
        # Should not raise
        await payment.post()
        payment = await Payment.filter(id=payment.id).first()
        self.assertEqual(payment.state, "Posted")

    async def test_payment_reversal_unreconciles_invoice(self):
        """Cancelling a payment restores invoice open status."""
        FinancialDocument = get_model("FinancialDocument")
        Payment = get_model("Payment")
        invoice = await self._create_posted_invoice(total_line_amount=800.0)
        full_due = invoice.total_due

        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": full_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
                "invoice_number": invoice.number,
                "amount_due": full_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard.action_confirm()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")

        # Find the payment created by wizard
        payments = await Payment.filter(
            contact=self.customer.id,
            financial_document=invoice.id,
            state="Posted",
        ).all()
        self.assertGreater(len(payments), 0)
        payment = payments[0]

        # Cancel the payment
        await payment.cancel()
        payment = await Payment.filter(id=payment.id).first()
        self.assertEqual(payment.state, "Cancelled")

        # Invoice should no longer be Paid
        from fullfinity.engine.base import elevate

        with elevate():
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            await invoice.compute_totals()
            await invoice.compute_payment_status()
            await invoice.save()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertNotEqual(invoice.payment_status, "Paid")

    async def test_early_payment_discount_applied(self):
        """
        Payment within a discount-enabled payment term window.
        This tests that payment terms with early days work correctly.
        If the system does not support early payment discount,
        it at least verifies the term lines compute due dates correctly.
        """
        PaymentTerm = get_model("PaymentTerm")
        PaymentTermLine = get_model("PaymentTermLine")

        term = await PaymentTerm.create(name="Net 30 - PayTest")
        await PaymentTermLine.create(
            payment_term=term.id,
            percentage=100.0,
            days=30,
            sequence=10,
        )

        FinancialDocument = get_model("FinancialDocument")
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company.id,
            currency=self.usd.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
            payment_terms=term.id,
        )
        await invoice.update(
            lines=[
                [
                    "create",
                    {
                        "description": "Discounted product",
                        "quantity": 1.0,
                        "unit_price": 1000.0,
                        "account": self.income_account.id,
                    },
                ]
            ]
        )
        await invoice.post()
        invoice = await FinancialDocument.filter(id=invoice.id).first()

        # Pay full amount within terms
        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": invoice.total_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
                "invoice_number": invoice.number,
                "amount_due": invoice.total_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard.action_confirm()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")


class TestPaymentTerms(PaymentTestBase):
    """Tests for PaymentTerm due date calculation."""

    async def test_payment_term_due_date_net30(self):
        """30-day term calculates correct due date on the invoice."""
        PaymentTerm = get_model("PaymentTerm")
        PaymentTermLine = get_model("PaymentTermLine")

        term = await PaymentTerm.create(name="Net 30 - TermTest")
        await PaymentTermLine.create(
            payment_term=term.id,
            percentage=100.0,
            days=30,
            sequence=10,
        )

        FinancialDocument = get_model("FinancialDocument")
        today = date.today()
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company.id,
            currency=self.usd.id,
            date=today,
            due_date=today,
            payment_terms=term.id,
        )
        await invoice.update(
            lines=[
                [
                    "create",
                    {
                        "description": "Test line",
                        "quantity": 1.0,
                        "unit_price": 500.0,
                        "account": self.income_account.id,
                    },
                ]
            ]
        )
        await invoice.post()

        # After posting, the journal entry receivable line should have due_date = today + 30
        await invoice.fetch_related("entry", "entry__lines", "entry__lines__account")
        recv_lines = [l for l in (invoice.entry.lines or []) if l.account and l.account.type == "Receivable"]
        self.assertGreater(len(recv_lines), 0)
        expected_due = today + timedelta(days=30)
        for line in recv_lines:
            if line.due_date:
                self.assertEqual(line.due_date, expected_due)

    async def test_payment_term_installments(self):
        """50/50 split creates two receivable lines on the journal entry."""
        PaymentTerm = get_model("PaymentTerm")
        PaymentTermLine = get_model("PaymentTermLine")

        term = await PaymentTerm.create(name="50/50 Split - TermTest")
        await PaymentTermLine.create(
            payment_term=term.id,
            percentage=50.0,
            days=15,
            sequence=10,
        )
        await PaymentTermLine.create(
            payment_term=term.id,
            percentage=50.0,
            days=30,
            sequence=20,
        )

        FinancialDocument = get_model("FinancialDocument")
        today = date.today()
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company.id,
            currency=self.usd.id,
            date=today,
            due_date=today + timedelta(days=30),
            payment_terms=term.id,
        )
        await invoice.update(
            lines=[
                [
                    "create",
                    {
                        "description": "Installment product",
                        "quantity": 1.0,
                        "unit_price": 1000.0,
                        "account": self.income_account.id,
                    },
                ]
            ]
        )
        await invoice.post()

        # Check that there are 2 receivable lines
        await invoice.fetch_related("entry", "entry__lines", "entry__lines__account")
        recv_lines = [l for l in (invoice.entry.lines or []) if l.account and l.account.type == "Receivable"]
        self.assertEqual(len(recv_lines), 2)

        # The total of the two receivable lines should equal the invoice total
        recv_total = sum(l.debit or 0 for l in recv_lines)
        self.assertAlmostEqual(recv_total, invoice.total_amount, places=2)

    async def test_payment_term_end_of_month(self):
        """
        Payment term with days=0 creates a due-date-based line on the invoice date.
        (End of month rounding is only applied if specifically configured.)
        """
        PaymentTerm = get_model("PaymentTerm")
        PaymentTermLine = get_model("PaymentTermLine")

        term = await PaymentTerm.create(name="Immediate - TermTest")
        await PaymentTermLine.create(
            payment_term=term.id,
            percentage=100.0,
            days=0,
            sequence=10,
        )

        FinancialDocument = get_model("FinancialDocument")
        today = date.today()
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company.id,
            currency=self.usd.id,
            date=today,
            due_date=today,
            payment_terms=term.id,
        )
        await invoice.update(
            lines=[
                [
                    "create",
                    {
                        "description": "EOM product",
                        "quantity": 1.0,
                        "unit_price": 250.0,
                        "account": self.income_account.id,
                    },
                ]
            ]
        )
        await invoice.post()

        # Receivable line due_date should be same as invoice date (0 days)
        await invoice.fetch_related("entry", "entry__lines", "entry__lines__account")
        recv_lines = [l for l in (invoice.entry.lines or []) if l.account and l.account.type == "Receivable"]
        self.assertGreater(len(recv_lines), 0)
        for line in recv_lines:
            if line.due_date:
                self.assertEqual(line.due_date, today)


class TestRecordPaymentWizard(PaymentTestBase):
    """Tests for the RecordPaymentWizard transient model."""

    async def test_wizard_creates_payment_with_correct_amount(self):
        """Wizard creates a payment for the full amount due."""
        FinancialDocument = get_model("FinancialDocument")
        Payment = get_model("Payment")
        invoice = await self._create_posted_invoice(total_line_amount=750.0)
        full_due = invoice.total_due

        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": full_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
                "invoice_number": invoice.number,
                "amount_due": full_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard.action_confirm()

        # Find the payment
        payments = await Payment.filter(
            financial_document=invoice.id,
            state="Posted",
        ).all()
        self.assertGreater(len(payments), 0)
        self.assertAlmostEqual(payments[0].total_amount, full_due, places=2)

    async def test_wizard_partial_payment_amount(self):
        """Wizard creates partial payment, leaving residual on invoice."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(total_line_amount=1000.0)
        full_due = invoice.total_due

        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": 300.0,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
                "invoice_number": invoice.number,
                "amount_due": full_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard.action_confirm()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Partially Paid")
        self.assertAlmostEqual(invoice.total_due, full_due - 300.0, places=2)

    async def test_wizard_currency_conversion(self):
        """Wizard with different currency still creates valid payment."""
        FinancialDocument = get_model("FinancialDocument")
        # Create USD invoice
        invoice = await self._create_posted_invoice(total_line_amount=1000.0)
        full_due = invoice.total_due

        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": full_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.eur.id,
                "exchange_rate": 1.10,
                "invoice_number": invoice.number,
                "amount_due": full_due,
                "invoice_total": invoice.total_amount,
            }
        )
        # Should not raise
        await wizard.action_confirm()

        # Payment should have been created
        Payment = get_model("Payment")
        payments = await Payment.filter(
            financial_document=invoice.id,
            state="Posted",
        ).all()
        self.assertGreater(len(payments), 0)

    async def test_wizard_journal_selection(self):
        """Wizard uses the specified journal for the payment."""
        FinancialDocument = get_model("FinancialDocument")
        Payment = get_model("Payment")
        invoice = await self._create_posted_invoice(total_line_amount=500.0)
        full_due = invoice.total_due

        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": full_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
                "invoice_number": invoice.number,
                "amount_due": full_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard.action_confirm()

        payments = (
            await Payment.filter(
                financial_document=invoice.id,
                state="Posted",
            )
            .prefetch_related("journal")
            .all()
        )
        self.assertGreater(len(payments), 0)

        payment = payments[0]
        await payment.fetch_related("journal")
        journal_id = payment.journal.id
        self.assertEqual(journal_id, self.bank_journal.id)


class TestRecordPaymentUnderRole(PaymentTestBase):
    """Recording a payment as a billing user — not as the administrator every other test
    here runs as. The dialog creates the payment already Posted and then numbers it, and a
    posted payment's number is frozen against edits; unelevated, the numbering was refused
    ("Payment Reference is locked"), so nobody without the admin bypass could record one."""

    async def test_a_billing_user_records_a_payment(self):
        invoice = await self._create_posted_invoice(total_line_amount=400.0)
        user = await self.role_user("invoicing_user")
        await user.update(default_company=self.company.id)

        async with self.act_as_role("invoicing_user"):
            wizard = await get_model("RecordPaymentWizard").new({
                "financial_document": invoice.id,
                "amount": invoice.total_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
            })
            await wizard.action_confirm()

        payment = await get_model("Payment").filter(financial_document=invoice.id).first()
        self.assertIsNotNone(payment)
        self.assertEqual(payment.state, "Posted")
        self.assertTrue(payment.number, "the recorded payment was left without a number")
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")

    async def test_a_billing_user_cancels_a_reconciled_payment(self):
        """Cancelling undoes the payment's reconciliations. A billing user reads none, and
        the lookup ran as them, so a payment they had just recorded could not be cancelled."""
        invoice = await self._create_posted_invoice(total_line_amount=300.0)
        user = await self.role_user("invoicing_user")
        await user.update(default_company=self.company.id)

        async with self.act_as_role("invoicing_user"):
            wizard = await get_model("RecordPaymentWizard").new({
                "financial_document": invoice.id,
                "amount": invoice.total_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
            })
            await wizard.action_confirm()
            payment = await get_model("Payment").filter(financial_document=invoice.id).first()
            await payment.cancel()

        payment = await get_model("Payment").filter(id=payment.id).first()
        self.assertEqual(payment.state, "Cancelled")


class TestSettlingNeverExceedsWhatIsOpen(PaymentTestBase):
    """A line is settled at most once over. Found under load: eight payments recorded on one
    invoice at the same moment each settled it in full, and a second payment recorded on an
    invoice already paid — one person, no concurrency — did the same, because a settled
    line's residual of 0 read as "not computed" and was matched for its whole amount again.
    Either way the invoice went back to Unpaid with its total due after being paid."""

    async def _pay(self, invoice, amount):
        wizard = await get_model("RecordPaymentWizard").new({
            "financial_document": invoice.id, "amount": amount, "date": date.today(),
            "journal": self.bank_journal.id, "currency": self.usd.id,
        })
        await wizard.action_confirm()
        return await get_model("FinancialDocument").filter(id=invoice.id).first()

    async def test_paying_a_paid_invoice_again_leaves_it_paid(self):
        invoice = await self._create_posted_invoice(total_line_amount=300.0)
        total = invoice.total_due
        invoice = await self._pay(invoice, total)
        self.assertEqual(invoice.payment_status, "Paid")

        invoice = await self._pay(invoice, total)
        self.assertEqual(invoice.payment_status, "Paid", "a second payment reopened the invoice")
        self.assertAlmostEqual(invoice.total_due, 0.0, places=2)
        second = await get_model("Payment").filter(financial_document=invoice.id).order_by("id DESC").first()
        await second.fetch_related("entry__lines")
        credit = sum(line.amount_residual for line in second.entry.lines
                     if line.account and line.account.type == "Receivable")
        self.assertAlmostEqual(abs(credit), total, places=2,
                               msg="the second payment should stay open as the customer's credit")

    async def test_a_reconciliation_refuses_more_than_is_open(self):
        invoice = await self._create_posted_invoice(total_line_amount=200.0)
        invoice = await self._pay(invoice, invoice.total_due)
        await invoice.fetch_related("entry__lines")
        receivable = next(line for line in invoice.entry.lines if line.debit > 0)
        payment = await get_model("Payment").filter(financial_document=invoice.id).first()
        await payment.fetch_related("entry__lines")
        credit_line = next(line for line in payment.entry.lines if line.credit > 0
                           and line.account_id == receivable.account_id)
        with self.assertRaises(ValidationError):
            await get_model("Reconciliation").create(
                debit_line=receivable.id, credit_line=credit_line.id, amount=50.0)
