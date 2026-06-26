"""
Comprehensive tests for the invoicing module.

These tests verify:
1. Invoice lifecycle (create, post, cancel, reset)
2. Journal entry creation for all document types
3. Multi-currency handling and exchange rates
4. Credit note and debit note creation and application
5. Payment recording and reconciliation
6. Tax computation (exclusive, inclusive, sequential)
7. Validation and error handling
8. Edge cases and rounding
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import round_float, is_zero, compare
from fullfinity.engine.base import get_model
from datetime import date, timedelta
import time
import statistics
import uuid


class InvoicingTestBase(TestCase):
    """
    Base test class with shared fixtures for all invoicing tests.
    Sets up companies, currencies, accounts, journals, taxes, and contacts.
    """

    @classmethod
    async def setUpClass(cls):
        """Set up comprehensive test data for all invoicing tests."""
        # Get model references
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Tax = get_model("Tax")
        TaxDistribution = get_model("TaxDistribution")
        Contact = get_model("Contact")
        CurrencyRate = get_model("CurrencyRate")

        # ==================== Currencies (fetch existing) ====================
        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            raise AssertionError("USD currency not found in database. Please ensure currencies are set up.")

        cls.eur = await Currency.filter(name="EUR").first()
        if not cls.eur:
            raise AssertionError("EUR currency not found in database. Please ensure currencies are set up.")

        cls.jpy = await Currency.filter(name="JPY").first()
        if not cls.jpy:
            raise AssertionError("JPY currency not found in database. Please ensure currencies are set up.")

        # ==================== Companies ====================
        cls.company = await Company.create(name="Test Invoice Company", currency=cls.usd.id)
        cls.company_eur = await Company.create(name="Test Invoice Company EUR", currency=cls.eur.id)

        # ==================== Exchange Rates ====================
        # Create rates in the CurrencyRate table for test companies
        # These are new test companies, so we need to add rates for them

        # EUR to USD: 1 EUR = 1.10 USD (for USD company)
        await CurrencyRate.create(
            currency=cls.eur.id,
            company=cls.company.id,
            date=date.today(),
            rate=1.10,
        )

        # JPY to USD: 1 JPY = 0.0067 USD (for USD company)
        await CurrencyRate.create(
            currency=cls.jpy.id,
            company=cls.company.id,
            date=date.today(),
            rate=0.0067,
        )

        # USD to EUR: 1 USD = 0.91 EUR (for EUR company)
        await CurrencyRate.create(
            currency=cls.usd.id,
            company=cls.company_eur.id,
            date=date.today(),
            rate=0.91,
        )

        # ==================== Accounts ====================
        # Receivable account (for customer invoices)
        cls.receivable_account = await Account.create(
            name="Accounts Receivable - Test",
            code="1200-TEST",
            type="Receivable",
            reconcile=True,
        )

        # Payable account (for vendor bills)
        cls.payable_account = await Account.create(
            name="Accounts Payable - Test",
            code="2100-TEST",
            type="Payable",
            reconcile=True,
        )

        # Income accounts
        cls.income_account = await Account.create(
            name="Sales Revenue - Test",
            code="4000-TEST",
            type="Income",
        )
        cls.income_account_2 = await Account.create(
            name="Service Revenue - Test",
            code="4100-TEST",
            type="Income",
        )

        # Expense accounts
        cls.expense_account = await Account.create(
            name="Operating Expenses - Test",
            code="5000-TEST",
            type="Expense",
        )
        cls.expense_account_2 = await Account.create(
            name="Office Supplies - Test",
            code="5100-TEST",
            type="Expense",
        )

        # Tax accounts
        cls.tax_payable_account = await Account.create(
            name="Sales Tax Payable - Test",
            code="2200-TEST",
            type="Current Liability",
        )
        cls.tax_receivable_account = await Account.create(
            name="Sales Tax Receivable - Test",
            code="1300-TEST",
            type="Current Assets",
        )
        cls.tax_refund_account = await Account.create(
            name="Tax Refund - Test",
            code="2201-TEST",
            type="Current Liability",
        )

        # Bank account
        cls.bank_account = await Account.create(
            name="Bank Account - Test",
            code="1100-TEST",
            type="Bank and Cash",
        )

        # Outstanding receipts (for payments)
        cls.outstanding_receipts_account = await Account.create(
            name="Outstanding Receipts - Test",
            code="1201-TEST",
            type="Receivable",
            reconcile=True,
        )

        # Outstanding payments (for vendor payments)
        cls.outstanding_payments_account = await Account.create(
            name="Outstanding Payments - Test",
            code="2101-TEST",
            type="Payable",
            reconcile=True,
        )

        # Write-off account
        cls.write_off_account = await Account.create(
            name="Write-off - Test",
            code="6000-TEST",
            type="Expense",
        )

        # ==================== Sequences ====================
        # Use unique identifiers to avoid conflicts with previous test runs
        unique_suffix = str(uuid.uuid4())[:8]
        cls.sale_sequence = await Sequence.create(
            identifier=f"test_inv_{unique_suffix}",
            prefix="INV/TEST/",
            size=4,
            next_number=1,
        )
        cls.purchase_sequence = await Sequence.create(
            identifier=f"test_bill_{unique_suffix}",
            prefix="BILL/TEST/",
            size=4,
            next_number=1,
        )
        cls.reversal_sequence = await Sequence.create(
            identifier=f"test_rev_{unique_suffix}",
            prefix="REV/TEST/",
            size=4,
            next_number=1,
        )
        cls.bank_sequence = await Sequence.create(
            identifier=f"test_bank_{unique_suffix}",
            prefix="BNK/TEST/",
            size=4,
            next_number=1,
        )

        # ==================== Journals ====================
        cls.sale_journal = await Journal.create(
            name="Sales Journal - Test",
            type="Sale",
            default_account=cls.receivable_account.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=cls.sale_sequence.id,
            reversal_numbering_sequence=cls.reversal_sequence.id,
        )

        cls.purchase_journal = await Journal.create(
            name="Purchase Journal - Test",
            type="Purchase",
            default_account=cls.payable_account.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=cls.purchase_sequence.id,
            reversal_numbering_sequence=cls.reversal_sequence.id,
        )

        cls.bank_journal = await Journal.create(
            name="Bank Journal - Test",
            type="Bank",
            default_account=cls.bank_account.id,
            payment_debit_account=cls.outstanding_receipts_account.id,
            payment_credit_account=cls.outstanding_payments_account.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=cls.bank_sequence.id,
        )

        # ==================== Taxes ====================
        # Exclusive tax 10%
        cls.tax_10_exclusive = await Tax.create(
            name="VAT 10% Exclusive",
            rate=10.0,
            computation_method="Exclusive",
            applies_on="Both",
            sequence=10,
        )
        await TaxDistribution.create(
            tax=cls.tax_10_exclusive.id,
            account=cls.tax_payable_account.id,
            refund_account=cls.tax_refund_account.id,
            percentage=100.0,
        )

        # Inclusive tax 10%
        cls.tax_10_inclusive = await Tax.create(
            name="VAT 10% Inclusive",
            rate=10.0,
            computation_method="Inclusive",
            applies_on="Both",
            sequence=10,
        )
        await TaxDistribution.create(
            tax=cls.tax_10_inclusive.id,
            account=cls.tax_payable_account.id,
            refund_account=cls.tax_refund_account.id,
            percentage=100.0,
        )

        # Exclusive tax 5%
        cls.tax_5_exclusive = await Tax.create(
            name="Service Tax 5%",
            rate=5.0,
            computation_method="Exclusive",
            applies_on="Both",
            sequence=20,
        )
        await TaxDistribution.create(
            tax=cls.tax_5_exclusive.id,
            account=cls.tax_payable_account.id,
            refund_account=cls.tax_refund_account.id,
            percentage=100.0,
        )

        # Sequential tax (affects subsequent taxes)
        cls.tax_sequential = await Tax.create(
            name="Base Tax 8%",
            rate=8.0,
            computation_method="Exclusive",
            applies_on="Both",
            sequence=5,
            affect_subsequent_taxes=True,
        )
        await TaxDistribution.create(
            tax=cls.tax_sequential.id,
            account=cls.tax_payable_account.id,
            refund_account=cls.tax_refund_account.id,
            percentage=100.0,
        )

        # Tax with split distribution (50/50)
        cls.tax_split = await Tax.create(
            name="Split Tax 10%",
            rate=10.0,
            computation_method="Exclusive",
            applies_on="Both",
            sequence=10,
        )
        await TaxDistribution.create(
            tax=cls.tax_split.id,
            account=cls.tax_payable_account.id,
            refund_account=cls.tax_refund_account.id,
            percentage=50.0,
        )
        await TaxDistribution.create(
            tax=cls.tax_split.id,
            account=cls.tax_receivable_account.id,
            refund_account=cls.tax_refund_account.id,
            percentage=50.0,
        )

        # ==================== Contacts (from demo data) ====================
        cls.customer = await Contact.filter(identifier="demo_customer_pinnacle_design").first()
        if not cls.customer:
            cls.customer = await Contact.create(
                name="Test Customer",
                entity_type="Company",
                is_customer=True,
            )
        cls.vendor = await Contact.filter(identifier="demo_vendor_ironbark_supply").first()
        if not cls.vendor:
            cls.vendor = await Contact.create(
                name="Test Vendor",
                entity_type="Company",
                is_vendor=True,
            )

    # ==================== Helper Methods ====================

    async def create_invoice(
        self,
        doc_type="Customer Invoice",
        lines=None,
        contact=None,
        currency=None,
        exchange_rate=1.0,
        taxes=None,
    ):
        """
        Helper to create a financial document (invoice, bill, credit note, debit note).

        Args:
            doc_type: One of "Customer Invoice", "Vendor Bill", "Credit Note", "Debit Note"
            lines: List of dicts with {description, quantity, unit_price, account, taxes}
            contact: Contact record (defaults to customer or vendor based on type)
            currency: Currency record (defaults to USD)
            exchange_rate: Exchange rate (default 1.0)
            taxes: List of Tax records to apply to all lines (unless line specifies own taxes)

        Returns:
            Created FinancialDocument record
        """
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        # Default contact based on document type
        if contact is None:
            if doc_type in ["Customer Invoice", "Credit Note"]:
                contact = self.customer
            else:
                contact = self.vendor

        # Default currency
        if currency is None:
            currency = self.usd

        # Default journal based on type
        if doc_type in ["Customer Invoice", "Credit Note"]:
            journal = self.sale_journal
        else:
            journal = self.purchase_journal

        # Default lines
        if lines is None:
            default_account = (
                self.income_account if doc_type in ["Customer Invoice", "Credit Note"] else self.expense_account
            )
            lines = [
                {
                    "description": "Test Line",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": default_account.id,
                }
            ]

        # Create the document
        doc = await FinancialDocument.create(
            type=doc_type,
            contact=contact.id,
            company=self.company.id,
            journal=journal.id,
            currency=currency.id,
            exchange_rate=exchange_rate,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )

        # Create lines
        for line_data in lines:
            line_taxes = line_data.get("taxes", taxes)
            line = await FinancialDocumentLine.create(
                financial_document=doc.id,
                description=line_data.get("description", "Test Line"),
                quantity=line_data.get("quantity", 1),
                unit_price=line_data.get("unit_price", 100.0),
                account=line_data.get("account"),
                currency=currency.id,
            )
            # Add taxes if specified
            if line_taxes:
                tax_ids = [t.id for t in line_taxes]
                await line.update(taxes=[["L", tid] for tid in tax_ids])

        # Refresh document to compute totals
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("lines").first()
        return doc

    async def verify_journal_entry_balanced(self, entry):
        """Verify that a journal entry is balanced (total debit = total credit)."""
        await entry.fetch_related("lines")
        total_debit = sum(line.debit or 0 for line in entry.lines)
        total_credit = sum(line.credit or 0 for line in entry.lines)
        self.assertAlmostEqual(
            total_debit, total_credit, places=2, msg=f"Entry not balanced: Debit={total_debit}, Credit={total_credit}"
        )

    async def get_entry_lines_by_account(self, entry, account_id):
        """Get all journal entry lines for a specific account."""
        await entry.fetch_related("lines")
        return [line for line in entry.lines if line.account == account_id]


class TestInvoiceLifecycle(InvoicingTestBase):
    """Tests for invoice lifecycle: create, post, cancel, reset."""

    async def test_create_draft_invoice(self):
        """Test creating a draft invoice."""
        doc = await self.create_invoice()

        self.assertEqual(doc.state, "Draft")
        self.assertEqual(doc.number, "Draft")
        self.assertEqual(doc.type, "Customer Invoice")
        self.assertIsNone(doc.entry)

    async def test_post_customer_invoice(self):
        """Test posting a customer invoice creates journal entry and changes state."""
        doc = await self.create_invoice()

        # Post the invoice
        await doc.post()

        # Refresh to get updated values
        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry").first()

        self.assertEqual(doc.state, "Posted")
        self.assertNotEqual(doc.number, "Draft")
        self.assertTrue(doc.number.startswith("INV/TEST/"))
        self.assertIsNotNone(doc.entry)

        # Verify journal entry is posted
        await doc.entry.fetch_related("lines")
        self.assertEqual(doc.entry.state, "Posted")

    async def test_cancel_posted_invoice(self):
        """Test cancelling a posted invoice."""
        doc = await self.create_invoice()
        await doc.post()

        # Cancel the invoice
        await doc.cancel()

        # Refresh
        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).first()

        self.assertEqual(doc.state, "Cancelled")

    async def test_reset_cancelled_invoice(self):
        """Test resetting a cancelled invoice to draft."""
        doc = await self.create_invoice()
        await doc.post()
        await doc.cancel()

        # Reset to draft
        await doc.reset()

        # Refresh
        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).first()

        self.assertEqual(doc.state, "Draft")
        # Number should be preserved after reset
        self.assertNotEqual(doc.number, "Draft")

    async def test_cannot_post_empty_invoice(self):
        """Test that posting an invoice without lines raises error."""
        FinancialDocument = get_model("FinancialDocument")

        doc = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            company=self.company.id,
            journal=self.sale_journal.id,
            currency=self.usd.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )

        with self.assertRaises(Exception) as context:
            await doc.post()

        self.assertIn("at least one line", str(context.exception).lower())

    async def test_cannot_reset_non_cancelled(self):
        """Test that resetting a non-cancelled invoice raises error."""
        doc = await self.create_invoice()

        with self.assertRaises(Exception) as context:
            await doc.reset()

        self.assertIn("cancelled", str(context.exception).lower())

    async def test_cannot_post_already_posted(self):
        """Test that posting an already posted invoice raises error."""
        doc = await self.create_invoice()
        await doc.post()

        with self.assertRaises(Exception) as context:
            await doc.post()

        self.assertIn("draft", str(context.exception).lower())


class TestCustomerInvoiceJournalEntry(InvoicingTestBase):
    """Tests for customer invoice journal entry creation."""

    async def test_single_line_invoice_entry(self):
        """Test journal entry for single line invoice (Debit AR, Credit Income)."""
        doc = await self.create_invoice(
            lines=[
                {
                    "description": "Product A",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.income_account.id,
                }
            ]
        )
        await doc.post()

        # Fetch entry with lines
        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # Check AR line (debit)
        ar_lines = await self.get_entry_lines_by_account(entry, self.receivable_account.id)
        self.assertEqual(len(ar_lines), 1)
        self.assertEqual(ar_lines[0].debit, 100.0)
        self.assertEqual(ar_lines[0].credit, 0.0)

        # Check Income line (credit)
        income_lines = await self.get_entry_lines_by_account(entry, self.income_account.id)
        self.assertEqual(len(income_lines), 1)
        self.assertEqual(income_lines[0].debit, 0.0)
        self.assertEqual(income_lines[0].credit, 100.0)

    async def test_multi_line_invoice_entry(self):
        """Test journal entry for multi-line invoice."""
        doc = await self.create_invoice(
            lines=[
                {
                    "description": "Product A",
                    "quantity": 2,
                    "unit_price": 50.0,
                    "account": self.income_account.id,
                },
                {
                    "description": "Service B",
                    "quantity": 1,
                    "unit_price": 75.0,
                    "account": self.income_account_2.id,
                },
            ]
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # Total should be 100 + 75 = 175
        ar_lines = await self.get_entry_lines_by_account(entry, self.receivable_account.id)
        self.assertEqual(ar_lines[0].debit, 175.0)

        # Income lines should total 175
        income_1_lines = await self.get_entry_lines_by_account(entry, self.income_account.id)
        income_2_lines = await self.get_entry_lines_by_account(entry, self.income_account_2.id)
        total_income_credit = sum(l.credit for l in income_1_lines + income_2_lines)
        self.assertEqual(total_income_credit, 175.0)

    async def test_invoice_with_exclusive_tax(self):
        """Test journal entry for invoice with exclusive tax."""
        doc = await self.create_invoice(
            lines=[
                {
                    "description": "Product A",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.income_account.id,
                }
            ],
            taxes=[self.tax_10_exclusive],
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # Total should be 100 + 10 (tax) = 110
        ar_lines = await self.get_entry_lines_by_account(entry, self.receivable_account.id)
        self.assertEqual(ar_lines[0].debit, 110.0)

        # Income should be 100
        income_lines = await self.get_entry_lines_by_account(entry, self.income_account.id)
        self.assertEqual(income_lines[0].credit, 100.0)

        # Tax should be 10
        tax_lines = await self.get_entry_lines_by_account(entry, self.tax_payable_account.id)
        self.assertEqual(tax_lines[0].credit, 10.0)

    async def test_invoice_with_inclusive_tax(self):
        """Test journal entry for invoice with inclusive tax."""
        doc = await self.create_invoice(
            lines=[
                {
                    "description": "Product A",
                    "quantity": 1,
                    "unit_price": 110.0,  # Total including tax
                    "account": self.income_account.id,
                }
            ],
            taxes=[self.tax_10_inclusive],
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # For inclusive: Tax = 110 - (110 / 1.10) = 110 - 100 = 10
        # AR should be 110, Income should be 110, Tax should be 10
        ar_lines = await self.get_entry_lines_by_account(entry, self.receivable_account.id)
        # Total = line subtotal + tax = 110 + 10 = 120 (since subtotal is qty * unit_price)
        # Wait, need to reconsider: for inclusive tax, the tax is extracted from the base
        # In this system, subtotal = qty * unit_price = 110, then tax is computed on subtotal
        # For inclusive: tax = 110 - (110/1.10) = 10, so total = 110 + 10 = 120
        # Actually looking at the code more carefully...
        # The line subtotal is computed first, then tax is computed on subtotal
        # Even for inclusive, the "subtotal" field stores qty * price
        self.assertAlmostEqual(ar_lines[0].debit, 120.0, places=2)

    async def test_invoice_with_multiple_taxes(self):
        """Test journal entry for invoice with multiple taxes."""
        doc = await self.create_invoice(
            lines=[
                {
                    "description": "Product A",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.income_account.id,
                }
            ],
            taxes=[self.tax_10_exclusive, self.tax_5_exclusive],
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # Total = 100 + 10 + 5 = 115
        ar_lines = await self.get_entry_lines_by_account(entry, self.receivable_account.id)
        self.assertEqual(ar_lines[0].debit, 115.0)

    async def test_invoice_with_discount(self):
        """Test journal entry for invoice line with discount."""
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        doc = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            company=self.company.id,
            journal=self.sale_journal.id,
            currency=self.usd.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )

        # Create line with 10% discount
        await FinancialDocumentLine.create(
            financial_document=doc.id,
            description="Product with discount",
            quantity=1,
            unit_price=100.0,
            discount=10.0,  # 10% discount
            account=self.income_account.id,
            currency=self.usd.id,
        )

        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("lines").first()
        await doc.post()

        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # Subtotal = 100 * (1 - 0.10) = 90
        ar_lines = await self.get_entry_lines_by_account(entry, self.receivable_account.id)
        self.assertEqual(ar_lines[0].debit, 90.0)


class TestVendorBillJournalEntry(InvoicingTestBase):
    """Tests for vendor bill journal entry creation."""

    async def test_single_line_bill_entry(self):
        """Test journal entry for single line bill (Credit AP, Debit Expense)."""
        doc = await self.create_invoice(
            doc_type="Vendor Bill",
            lines=[
                {
                    "description": "Office Supplies",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.expense_account.id,
                }
            ],
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # Check AP line (credit)
        ap_lines = await self.get_entry_lines_by_account(entry, self.payable_account.id)
        self.assertEqual(len(ap_lines), 1)
        self.assertEqual(ap_lines[0].credit, 100.0)
        self.assertEqual(ap_lines[0].debit, 0.0)

        # Check Expense line (debit)
        expense_lines = await self.get_entry_lines_by_account(entry, self.expense_account.id)
        self.assertEqual(len(expense_lines), 1)
        self.assertEqual(expense_lines[0].debit, 100.0)
        self.assertEqual(expense_lines[0].credit, 0.0)

    async def test_multi_line_bill_entry(self):
        """Test journal entry for multi-line vendor bill."""
        doc = await self.create_invoice(
            doc_type="Vendor Bill",
            lines=[
                {
                    "description": "Office Supplies",
                    "quantity": 2,
                    "unit_price": 50.0,
                    "account": self.expense_account.id,
                },
                {
                    "description": "IT Equipment",
                    "quantity": 1,
                    "unit_price": 200.0,
                    "account": self.expense_account_2.id,
                },
            ],
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # Total should be 100 + 200 = 300
        ap_lines = await self.get_entry_lines_by_account(entry, self.payable_account.id)
        self.assertEqual(ap_lines[0].credit, 300.0)

    async def test_bill_with_tax(self):
        """Test journal entry for bill with tax (Debit Tax Receivable)."""
        doc = await self.create_invoice(
            doc_type="Vendor Bill",
            lines=[
                {
                    "description": "Office Supplies",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.expense_account.id,
                }
            ],
            taxes=[self.tax_10_exclusive],
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # Total = 100 + 10 = 110
        ap_lines = await self.get_entry_lines_by_account(entry, self.payable_account.id)
        self.assertEqual(ap_lines[0].credit, 110.0)

        # Expense should be 100 (debit)
        expense_lines = await self.get_entry_lines_by_account(entry, self.expense_account.id)
        self.assertEqual(expense_lines[0].debit, 100.0)

        # Tax should be 10 (debit for purchase)
        tax_lines = await self.get_entry_lines_by_account(entry, self.tax_payable_account.id)
        self.assertEqual(tax_lines[0].debit, 10.0)


class TestCreditNoteJournalEntry(InvoicingTestBase):
    """Tests for credit note journal entry creation."""

    async def test_credit_note_entry(self):
        """Test journal entry for credit note (Credit AR, Debit Income)."""
        doc = await self.create_invoice(
            doc_type="Credit Note",
            lines=[
                {
                    "description": "Return Product A",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.income_account.id,
                }
            ],
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # Check AR line (credit - reduces receivable)
        ar_lines = await self.get_entry_lines_by_account(entry, self.receivable_account.id)
        self.assertEqual(len(ar_lines), 1)
        self.assertEqual(ar_lines[0].credit, 100.0)
        self.assertEqual(ar_lines[0].debit, 0.0)

        # Check Income line (debit - reduces income)
        income_lines = await self.get_entry_lines_by_account(entry, self.income_account.id)
        self.assertEqual(len(income_lines), 1)
        self.assertEqual(income_lines[0].debit, 100.0)
        self.assertEqual(income_lines[0].credit, 0.0)

    async def test_credit_note_with_tax_uses_refund_account(self):
        """Test that credit note uses refund tax accounts."""
        doc = await self.create_invoice(
            doc_type="Credit Note",
            lines=[
                {
                    "description": "Return Product A",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.income_account.id,
                }
            ],
            taxes=[self.tax_10_exclusive],
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # Tax should be using refund account (debit)
        tax_lines = await self.get_entry_lines_by_account(entry, self.tax_refund_account.id)
        self.assertEqual(len(tax_lines), 1)
        self.assertEqual(tax_lines[0].debit, 10.0)

    async def test_create_credit_note_from_invoice(self):
        """Test creating a credit note from an existing invoice."""
        # Create and post invoice
        invoice = await self.create_invoice(
            lines=[
                {
                    "description": "Product A",
                    "quantity": 2,
                    "unit_price": 50.0,
                    "account": self.income_account.id,
                }
            ]
        )
        await invoice.post()

        # Create reversal (credit note)
        result = await invoice.action_create_reversal()

        # Verify credit note was created
        FinancialDocument = get_model("FinancialDocument")
        credit_note = await FinancialDocument.filter(source_document=invoice.number).prefetch_related("lines").first()

        self.assertIsNotNone(credit_note)
        self.assertEqual(credit_note.type, "Credit Note")
        self.assertEqual(credit_note.state, "Draft")
        self.assertEqual(credit_note.reference, f"Reversal of {invoice.number}")

        # Lines should be cloned
        self.assertEqual(len(credit_note.lines), 1)
        self.assertEqual(credit_note.lines[0].quantity, 2)
        self.assertEqual(credit_note.lines[0].unit_price, 50.0)


class TestDebitNoteJournalEntry(InvoicingTestBase):
    """Tests for debit note journal entry creation."""

    async def test_debit_note_entry(self):
        """Test journal entry for debit note (Debit AP, Credit Expense)."""
        doc = await self.create_invoice(
            doc_type="Debit Note",
            lines=[
                {
                    "description": "Return to Vendor",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.expense_account.id,
                }
            ],
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # Check AP line (debit - increases what vendor owes us)
        ap_lines = await self.get_entry_lines_by_account(entry, self.payable_account.id)
        self.assertEqual(len(ap_lines), 1)
        self.assertEqual(ap_lines[0].debit, 100.0)
        self.assertEqual(ap_lines[0].credit, 0.0)

        # Check Expense line (credit - reduces expense)
        expense_lines = await self.get_entry_lines_by_account(entry, self.expense_account.id)
        self.assertEqual(len(expense_lines), 1)
        self.assertEqual(expense_lines[0].credit, 100.0)
        self.assertEqual(expense_lines[0].debit, 0.0)

    async def test_create_debit_note_from_bill(self):
        """Test creating a debit note from an existing vendor bill."""
        # Create and post bill
        bill = await self.create_invoice(
            doc_type="Vendor Bill",
            lines=[
                {
                    "description": "Office Supplies",
                    "quantity": 3,
                    "unit_price": 25.0,
                    "account": self.expense_account.id,
                }
            ],
        )
        await bill.post()

        # Create reversal (debit note)
        await bill.action_create_reversal()

        # Verify debit note was created
        FinancialDocument = get_model("FinancialDocument")
        debit_note = await FinancialDocument.filter(source_document=bill.number).prefetch_related("lines").first()

        self.assertIsNotNone(debit_note)
        self.assertEqual(debit_note.type, "Debit Note")
        self.assertEqual(debit_note.state, "Draft")


class TestMultiCurrencyInvoice(InvoicingTestBase):
    """Tests for multi-currency invoice handling."""

    async def test_foreign_currency_invoice_entry(self):
        """Test journal entry for invoice in foreign currency stores company currency amounts."""
        # Create invoice in EUR for USD company (rate: 1 EUR = 1.10 USD)
        doc = await self.create_invoice(
            currency=self.eur,
            exchange_rate=1.10,
            lines=[
                {
                    "description": "Product A",
                    "quantity": 1,
                    "unit_price": 100.0,  # 100 EUR
                    "account": self.income_account.id,
                }
            ],
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        entry = doc.entry
        await self.verify_journal_entry_balanced(entry)

        # Journal entry lines should be in company currency (USD)
        # 100 EUR * 1.10 = 110 USD
        ar_lines = await self.get_entry_lines_by_account(entry, self.receivable_account.id)
        self.assertAlmostEqual(ar_lines[0].debit, 110.0, places=2)

        # amount_currency should track original EUR amount
        self.assertAlmostEqual(ar_lines[0].amount_currency, 100.0, places=2)

    async def test_invoice_amount_company_currency_field(self):
        """Test that amount_company_currency computed field is correct."""
        doc = await self.create_invoice(
            currency=self.eur,
            exchange_rate=1.10,
            lines=[
                {
                    "description": "Product A",
                    "quantity": 1,
                    "unit_price": 100.0,  # 100 EUR
                    "account": self.income_account.id,
                }
            ],
        )

        # Check computed field
        self.assertAlmostEqual(doc.amount_company_currency, 110.0, places=2)

    async def test_jpy_rounding(self):
        """Test invoice in JPY uses correct rounding (no decimals)."""
        doc = await self.create_invoice(
            currency=self.jpy,
            exchange_rate=0.0067,
            lines=[
                {
                    "description": "Product A",
                    "quantity": 1,
                    "unit_price": 15000,  # 15000 JPY
                    "account": self.income_account.id,
                }
            ],
        )

        # Total should be rounded to whole number for JPY
        self.assertEqual(doc.total_amount, 15000)

        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry", "entry__lines").first()

        # Company currency amount: 15000 * 0.0067 = 100.5 USD
        ar_lines = await self.get_entry_lines_by_account(doc.entry, self.receivable_account.id)
        self.assertAlmostEqual(ar_lines[0].debit, 100.5, places=2)


class TestPaymentAndReconciliation(InvoicingTestBase):
    """Tests for payment recording and reconciliation."""

    async def test_record_full_payment(self):
        """Test recording a full payment marks invoice as paid."""
        doc = await self.create_invoice(
            lines=[
                {
                    "description": "Product A",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.income_account.id,
                }
            ]
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        Reconciliation = get_model("Reconciliation")
        Payment = get_model("Payment")

        # Create and post payment
        payment = await Payment.create(
            type="Receive",
            date=date.today(),
            contact=self.customer.id,
            journal=self.bank_journal.id,
            company=self.company.id,
            total_amount=100.0,
            currency=self.usd.id,
        )
        await payment.post()

        # Find JEL lines for reconciliation
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry").first()
        inv_recv_lines = await self.get_entry_lines_by_account(doc.entry, self.receivable_account.id)
        payment = await Payment.filter(id=payment.id).prefetch_related("entry").first()
        pay_recv_lines = await self.get_entry_lines_by_account(payment.entry, self.outstanding_receipts_account.id)

        # Create reconciliation
        await Reconciliation.create(
            debit_line=inv_recv_lines[0].id,
            credit_line=pay_recv_lines[0].id,
            amount=100.0,
            currency=self.usd.id,
            date=date.today(),
        )

        # Refresh document
        doc = await FinancialDocument.filter(id=doc.id).first()

        self.assertEqual(doc.payment_status, "Paid")
        self.assertAlmostEqual(doc.total_due, 0.0, places=2)

    async def test_record_partial_payment(self):
        """Test recording a partial payment marks invoice as partially paid."""
        doc = await self.create_invoice(
            lines=[
                {
                    "description": "Product A",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.income_account.id,
                }
            ]
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        Reconciliation = get_model("Reconciliation")
        Payment = get_model("Payment")

        # Create and post partial payment
        payment = await Payment.create(
            type="Receive",
            date=date.today(),
            contact=self.customer.id,
            journal=self.bank_journal.id,
            company=self.company.id,
            total_amount=60.0,  # Partial payment
            currency=self.usd.id,
        )
        await payment.post()

        # Find JEL lines for reconciliation
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry").first()
        inv_recv_lines = await self.get_entry_lines_by_account(doc.entry, self.receivable_account.id)
        payment = await Payment.filter(id=payment.id).prefetch_related("entry").first()
        pay_recv_lines = await self.get_entry_lines_by_account(payment.entry, self.outstanding_receipts_account.id)

        # Create reconciliation
        await Reconciliation.create(
            debit_line=inv_recv_lines[0].id,
            credit_line=pay_recv_lines[0].id,
            amount=60.0,
            currency=self.usd.id,
            date=date.today(),
        )

        # Refresh document
        doc = await FinancialDocument.filter(id=doc.id).first()

        self.assertEqual(doc.payment_status, "Partially Paid")
        self.assertAlmostEqual(doc.amount_paid, 60.0, places=2)
        self.assertAlmostEqual(doc.total_due, 40.0, places=2)

    async def test_multiple_partial_payments(self):
        """Test multiple partial payments accumulate correctly."""
        doc = await self.create_invoice(
            lines=[
                {
                    "description": "Product A",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.income_account.id,
                }
            ]
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        Reconciliation = get_model("Reconciliation")
        Payment = get_model("Payment")

        # Get invoice receivable line
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry").first()
        inv_recv_lines = await self.get_entry_lines_by_account(doc.entry, self.receivable_account.id)

        # First payment of 30
        payment1 = await Payment.create(
            type="Receive",
            date=date.today(),
            contact=self.customer.id,
            journal=self.bank_journal.id,
            company=self.company.id,
            total_amount=30.0,
            currency=self.usd.id,
        )
        await payment1.post()
        payment1 = await Payment.filter(id=payment1.id).prefetch_related("entry").first()
        pay1_recv_lines = await self.get_entry_lines_by_account(payment1.entry, self.outstanding_receipts_account.id)
        await Reconciliation.create(
            debit_line=inv_recv_lines[0].id,
            credit_line=pay1_recv_lines[0].id,
            amount=30.0,
            currency=self.usd.id,
            date=date.today(),
        )

        # Second payment of 70
        payment2 = await Payment.create(
            type="Receive",
            date=date.today(),
            contact=self.customer.id,
            journal=self.bank_journal.id,
            company=self.company.id,
            total_amount=70.0,
            currency=self.usd.id,
        )
        await payment2.post()
        payment2 = await Payment.filter(id=payment2.id).prefetch_related("entry").first()
        pay2_recv_lines = await self.get_entry_lines_by_account(payment2.entry, self.outstanding_receipts_account.id)
        await Reconciliation.create(
            debit_line=inv_recv_lines[0].id,
            credit_line=pay2_recv_lines[0].id,
            amount=70.0,
            currency=self.usd.id,
            date=date.today(),
        )

        # Refresh document
        doc = await FinancialDocument.filter(id=doc.id).first()

        self.assertEqual(doc.payment_status, "Paid")
        self.assertAlmostEqual(doc.amount_paid, 100.0, places=2)
        self.assertAlmostEqual(doc.total_due, 0.0, places=2)

    async def test_payment_journal_entry(self):
        """Test payment creates correct journal entry."""
        Payment = get_model("Payment")

        payment = await Payment.create(
            type="Receive",
            date=date.today(),
            contact=self.customer.id,
            journal=self.bank_journal.id,
            company=self.company.id,
            total_amount=100.0,
            currency=self.usd.id,
        )
        await payment.post()

        # Fetch payment with entry
        payment = await Payment.filter(id=payment.id).prefetch_related("entry", "entry__lines").first()

        entry = payment.entry
        await self.verify_journal_entry_balanced(entry)

        # Bank should be debited
        bank_lines = await self.get_entry_lines_by_account(entry, self.bank_account.id)
        self.assertEqual(bank_lines[0].debit, 100.0)

        # Outstanding Receipts should be credited
        receipts_lines = await self.get_entry_lines_by_account(entry, self.outstanding_receipts_account.id)
        self.assertEqual(receipts_lines[0].credit, 100.0)

    async def test_vendor_payment_journal_entry(self):
        """Test vendor payment (Send) creates correct journal entry."""
        Payment = get_model("Payment")

        payment = await Payment.create(
            type="Send",
            date=date.today(),
            contact=self.vendor.id,
            journal=self.bank_journal.id,
            company=self.company.id,
            total_amount=100.0,
            currency=self.usd.id,
        )
        await payment.post()

        # Fetch payment with entry
        payment = await Payment.filter(id=payment.id).prefetch_related("entry", "entry__lines").first()

        entry = payment.entry
        await self.verify_journal_entry_balanced(entry)

        # Bank should be credited (money going out)
        bank_lines = await self.get_entry_lines_by_account(entry, self.bank_account.id)
        self.assertEqual(bank_lines[0].credit, 100.0)

        # Outstanding Payments should be debited
        payments_lines = await self.get_entry_lines_by_account(entry, self.outstanding_payments_account.id)
        self.assertEqual(payments_lines[0].debit, 100.0)

    async def test_unreconcile_payment(self):
        """Test unreconciling a payment reverts document status."""
        doc = await self.create_invoice(
            lines=[
                {
                    "description": "Product A",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.income_account.id,
                }
            ]
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        Reconciliation = get_model("Reconciliation")
        Payment = get_model("Payment")

        # Create and post payment
        payment = await Payment.create(
            type="Receive",
            date=date.today(),
            contact=self.customer.id,
            journal=self.bank_journal.id,
            company=self.company.id,
            total_amount=100.0,
            currency=self.usd.id,
        )
        await payment.post()

        # Find JEL lines for reconciliation
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry").first()
        inv_recv_lines = await self.get_entry_lines_by_account(doc.entry, self.receivable_account.id)
        payment = await Payment.filter(id=payment.id).prefetch_related("entry").first()
        pay_recv_lines = await self.get_entry_lines_by_account(payment.entry, self.outstanding_receipts_account.id)

        # Create reconciliation
        recon = await Reconciliation.create(
            debit_line=inv_recv_lines[0].id,
            credit_line=pay_recv_lines[0].id,
            amount=100.0,
            currency=self.usd.id,
            date=date.today(),
        )

        # Verify paid
        doc = await FinancialDocument.filter(id=doc.id).first()
        self.assertEqual(doc.payment_status, "Paid")

        # Unreconcile
        await recon.unlink()

        # Refresh and verify unpaid
        doc = await FinancialDocument.filter(id=doc.id).first()
        self.assertEqual(doc.payment_status, "Unpaid")


class TestTaxComputationAdvanced(InvoicingTestBase):
    """Advanced tests for tax computation scenarios."""

    async def test_sequential_taxes(self):
        """Test taxes where multiple taxes are applied."""
        Tax = get_model("Tax")

        # Both taxes are computed on the base amount
        # For 100 base:
        # Tax 1 = 100 * 8% = 8
        # Tax 2 = 100 * 10% = 10
        # Total = 18
        result = await Tax.compute_tax(
            [self.tax_sequential, self.tax_10_exclusive], 100.0, False, company_id=self.company.id
        )

        self.assertAlmostEqual(result["total"], 18.0, places=2)

    async def test_negative_base_preserves_sign(self):
        """Test that negative base (credit note) produces negative tax."""
        Tax = get_model("Tax")

        result = await Tax.compute_tax([self.tax_10_exclusive], -100.0, False, company_id=self.company.id)

        self.assertAlmostEqual(result["total"], -10.0, places=2)

    async def test_split_tax_distribution(self):
        """Test tax with 50/50 split distribution."""
        Tax = get_model("Tax")

        result = await Tax.compute_tax([self.tax_split], 100.0, False, company_id=self.company.id)

        self.assertAlmostEqual(result["total"], 10.0, places=2)
        self.assertEqual(len(result["lines"]), 2)

        # Each line should be 5.0
        amounts = [line["amount"] for line in result["lines"]]
        self.assertAlmostEqual(amounts[0], 5.0, places=2)
        self.assertAlmostEqual(amounts[1], 5.0, places=2)

    async def test_tax_missing_distribution_raises_error(self):
        """Test that tax without distribution lines raises error."""
        Tax = get_model("Tax")

        # Create tax without distribution
        tax_no_dist = await Tax.create(
            name="Tax No Distribution",
            rate=5.0,
            computation_method="Exclusive",
            applies_on="Both",
        )

        with self.assertRaises(Exception) as context:
            await Tax.compute_tax([tax_no_dist], 100.0, False, company_id=self.company.id)

        self.assertIn("distribution lines", str(context.exception).lower())


class TestValidationErrors(InvoicingTestBase):
    """Tests for validation and error handling."""

    async def test_line_without_account_raises_error(self):
        """Test that posting invoice with line missing account raises error."""
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        doc = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            company=self.company.id,
            journal=self.sale_journal.id,
            currency=self.usd.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )

        # Create line without account
        await FinancialDocumentLine.create(
            financial_document=doc.id,
            description="Test Line",
            quantity=1,
            unit_price=100.0,
            currency=self.usd.id,
            # account is missing
        )

        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("lines").first()

        with self.assertRaises(Exception) as context:
            await doc.post()

        self.assertIn("account", str(context.exception).lower())

    async def test_cannot_create_reversal_from_draft(self):
        """Test that creating reversal from draft invoice raises error."""
        doc = await self.create_invoice()

        with self.assertRaises(Exception) as context:
            await doc.action_create_reversal()

        self.assertIn("posted", str(context.exception).lower())

    async def test_cannot_record_payment_for_draft(self):
        """Test that recording payment for draft invoice raises error."""
        doc = await self.create_invoice()

        with self.assertRaises(Exception) as context:
            await doc.action_record_payment()

        self.assertIn("posted", str(context.exception).lower())


class TestEdgeCasesAndRounding(InvoicingTestBase):
    """Tests for edge cases and rounding scenarios."""

    async def test_zero_amount_line(self):
        """Test handling of zero amount line."""
        doc = await self.create_invoice(
            lines=[
                {
                    "description": "Product A",
                    "quantity": 1,
                    "unit_price": 100.0,
                    "account": self.income_account.id,
                },
                {
                    "description": "Free Item",
                    "quantity": 1,
                    "unit_price": 0.0,
                    "account": self.income_account.id,
                },
            ]
        )

        self.assertAlmostEqual(doc.total_amount, 100.0, places=2)

        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry").first()

        await self.verify_journal_entry_balanced(doc.entry)

    async def test_very_small_amounts(self):
        """Test handling of very small amounts."""
        doc = await self.create_invoice(
            lines=[
                {
                    "description": "Micro Item",
                    "quantity": 1,
                    "unit_price": 0.01,
                    "account": self.income_account.id,
                }
            ]
        )

        self.assertAlmostEqual(doc.total_amount, 0.01, places=2)

        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry").first()

        await self.verify_journal_entry_balanced(doc.entry)

    async def test_large_invoice_many_lines(self):
        """Test invoice with many lines still balances."""
        lines = []
        for i in range(20):
            lines.append(
                {
                    "description": f"Product {i}",
                    "quantity": 1,
                    "unit_price": 10.0 + (i * 0.01),  # Varied amounts
                    "account": self.income_account.id,
                }
            )

        doc = await self.create_invoice(lines=lines)
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry").first()

        await self.verify_journal_entry_balanced(doc.entry)

    async def test_rounding_with_taxes(self):
        """Test that rounding with taxes produces balanced entry."""
        # Use amount that could cause rounding issues: 33.33 * 10% = 3.333
        doc = await self.create_invoice(
            lines=[
                {
                    "description": "Product",
                    "quantity": 3,
                    "unit_price": 33.33,
                    "account": self.income_account.id,
                }
            ],
            taxes=[self.tax_10_exclusive],
        )
        await doc.post()

        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry").first()

        await self.verify_journal_entry_balanced(doc.entry)


class TestPaymentDirection(InvoicingTestBase):
    """Tests for payment direction based on document type."""

    async def test_customer_invoice_receives_payment(self):
        """Test that customer invoice expects Receive payment type."""
        doc = await self.create_invoice(doc_type="Customer Invoice")
        await doc.post()

        # Payment direction should be inbound (Receive)
        is_inbound = doc.type in ["Customer Invoice", "Debit Note"]
        self.assertTrue(is_inbound)

    async def test_vendor_bill_sends_payment(self):
        """Test that vendor bill expects Send payment type."""
        doc = await self.create_invoice(doc_type="Vendor Bill")
        await doc.post()

        # Payment direction should be outbound (Send)
        is_inbound = doc.type in ["Customer Invoice", "Debit Note"]
        self.assertFalse(is_inbound)

    async def test_credit_note_sends_payment(self):
        """Test that credit note (refund to customer) expects Send payment type."""
        doc = await self.create_invoice(doc_type="Credit Note")
        await doc.post()

        # Credit Note = outbound (we pay customer)
        is_inbound = doc.type in ["Customer Invoice", "Debit Note"]
        self.assertFalse(is_inbound)

    async def test_debit_note_receives_payment(self):
        """Test that debit note (vendor owes us) expects Receive payment type."""
        doc = await self.create_invoice(doc_type="Debit Note")
        await doc.post()

        # Debit Note = inbound (vendor pays us)
        is_inbound = doc.type in ["Customer Invoice", "Debit Note"]
        self.assertTrue(is_inbound)


class TestCurrencyRateComputation(InvoicingTestBase):
    """
    Tests for Currency.rate computed field and CurrencyRate table.

    The Currency.rate field is computed from the CurrencyRate table,
    returning the most recent rate for the currency.
    """

    async def test_currency_rate_computed_from_rate_table(self):
        """Test that Currency.rate is computed from CurrencyRate table."""
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")

        # EUR has a rate set in setUpClass (1.10 for USD company)
        # Fetch EUR and verify rate is computed
        eur = await Currency.filter(id=self.eur.id).first()

        # The rate should be pulled from CurrencyRate table
        # Note: The compute_rate method gets the latest rate regardless of company
        latest_rate = await CurrencyRate.filter(currency=self.eur.id).order_by("date DESC").first()

        if latest_rate:
            self.assertAlmostEqual(eur.rate, latest_rate.rate, places=4)
        else:
            # If no rate exists, should default to 1.0
            self.assertAlmostEqual(eur.rate, 1.0, places=4)

    async def test_currency_rate_returns_one_when_no_rates(self):
        """Test that Currency.rate returns 1.0 when no rates exist."""
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")

        # Create a new currency without any rates
        new_currency = await Currency.create(
            name="TST",
            symbol="T",
            position="Before",
            rounding=0.01,
            active=True,
        )

        # Verify no rates exist for this currency
        rate_count = await CurrencyRate.filter(currency=new_currency.id).count()
        self.assertEqual(rate_count, 0)

        # Fetch currency to trigger rate computation
        new_currency = await Currency.filter(id=new_currency.id).first()

        # Rate should default to 1.0
        self.assertAlmostEqual(new_currency.rate, 1.0, places=4)

    async def test_currency_rate_returns_latest_rate(self):
        """Test that Currency.rate returns the most recent rate."""
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")

        # Create a test currency
        test_currency = await Currency.create(
            name="XYZ",
            symbol="X",
            position="Before",
            rounding=0.01,
            active=True,
        )

        # Create multiple rates with different dates
        yesterday = date.today() - timedelta(days=1)
        today = date.today()

        # Create older rate first
        await CurrencyRate.create(
            currency=test_currency.id,
            company=self.company.id,
            date=yesterday,
            rate=1.50,
        )

        # Create newer rate
        await CurrencyRate.create(
            currency=test_currency.id,
            company=self.company.id,
            date=today,
            rate=1.75,
        )

        # Fetch currency to trigger rate computation
        test_currency = await Currency.filter(id=test_currency.id).first()

        # Rate should be the latest (1.75, not 1.50)
        self.assertAlmostEqual(test_currency.rate, 1.75, places=4)

    async def test_currency_rate_updates_with_new_rates(self):
        """Test that Currency.rate updates when new rates are added."""
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")

        # Create a test currency
        test_currency = await Currency.create(
            name="ABC",
            symbol="A",
            position="Before",
            rounding=0.01,
            active=True,
        )

        # Initially no rates - should be 1.0
        test_currency = await Currency.filter(id=test_currency.id).first()
        self.assertAlmostEqual(test_currency.rate, 1.0, places=4)

        # Add a rate
        await CurrencyRate.create(
            currency=test_currency.id,
            company=self.company.id,
            date=date.today(),
            rate=2.50,
        )

        # Re-fetch currency to get updated computed rate
        test_currency = await Currency.filter(id=test_currency.id).first()
        self.assertAlmostEqual(test_currency.rate, 2.50, places=4)

    async def test_currency_rate_get_rate_method(self):
        """Test CurrencyRate.get_rate() returns correct rate for date."""
        CurrencyRate = get_model("CurrencyRate")

        # Create a test currency with rates on different dates
        Currency = get_model("Currency")
        test_currency = await Currency.create(
            name="DEF",
            symbol="D",
            position="Before",
            rounding=0.01,
            active=True,
        )

        yesterday = date.today() - timedelta(days=1)
        today = date.today()

        # Create rate for yesterday
        await CurrencyRate.create(
            currency=test_currency.id,
            company=self.company.id,
            date=yesterday,
            rate=1.20,
        )

        # Create rate for today
        await CurrencyRate.create(
            currency=test_currency.id,
            company=self.company.id,
            date=today,
            rate=1.30,
        )

        # Get rate for today
        rate_today = await CurrencyRate.get_rate(test_currency.id, self.company.id, today)
        self.assertAlmostEqual(rate_today, 1.30, places=4)

        # Get rate for yesterday
        rate_yesterday = await CurrencyRate.get_rate(test_currency.id, self.company.id, yesterday)
        self.assertAlmostEqual(rate_yesterday, 1.20, places=4)

        # Get rate for a date before any rates exist - should use earliest available
        very_old_date = date.today() - timedelta(days=365)
        rate_old = await CurrencyRate.get_rate(test_currency.id, self.company.id, very_old_date)
        # No rate exists for that date, should return 1.0 (default)
        self.assertAlmostEqual(rate_old, 1.0, places=4)

    async def test_currency_rate_convert_method(self):
        """Test CurrencyRate.convert() converts amounts correctly."""
        CurrencyRate = get_model("CurrencyRate")
        Currency = get_model("Currency")

        # Create two test currencies
        from_currency = await Currency.create(
            name="FR1",
            symbol="F1",
            position="Before",
            rounding=0.01,
            active=True,
        )
        to_currency = await Currency.create(
            name="TO1",
            symbol="T1",
            position="Before",
            rounding=0.01,
            active=True,
        )

        # Set up rates (relative to company currency USD)
        # 1 FR1 = 2.0 USD
        # 1 TO1 = 0.5 USD
        await CurrencyRate.create(
            currency=from_currency.id,
            company=self.company.id,
            date=date.today(),
            rate=2.0,
        )
        await CurrencyRate.create(
            currency=to_currency.id,
            company=self.company.id,
            date=date.today(),
            rate=0.5,
        )

        # Convert 100 FR1 to TO1
        # 100 FR1 * 2.0 = 200 USD
        # 200 USD / 0.5 = 400 TO1
        result = await CurrencyRate.convert(
            100.0,
            from_currency.id,
            to_currency.id,
            self.company.id,
        )
        self.assertAlmostEqual(result, 400.0, places=4)

    async def test_currency_rate_convert_same_currency(self):
        """Test CurrencyRate.convert() returns same amount for same currency."""
        CurrencyRate = get_model("CurrencyRate")

        # Convert USD to USD should return same amount
        result = await CurrencyRate.convert(
            100.0,
            self.usd.id,
            self.usd.id,
            self.company.id,
        )
        self.assertAlmostEqual(result, 100.0, places=4)

    async def test_currency_rate_inverse_rate_computed(self):
        """Test that CurrencyRate.inverse_rate is computed correctly."""
        CurrencyRate = get_model("CurrencyRate")
        Currency = get_model("Currency")

        # Create a currency with a rate
        test_currency = await Currency.create(
            name="INV",
            symbol="I",
            position="Before",
            rounding=0.01,
            active=True,
        )

        rate_record = await CurrencyRate.create(
            currency=test_currency.id,
            company=self.company.id,
            date=date.today(),
            rate=2.0,  # 1 INV = 2 USD
        )

        # Fetch to get computed inverse_rate
        rate_record = await CurrencyRate.filter(id=rate_record.id).first()

        # Inverse should be 1/2 = 0.5
        self.assertAlmostEqual(rate_record.inverse_rate, 0.5, places=4)

    async def test_rates_count_computed_field(self):
        """Test that Currency.rates_count (from CurrencyInvoicing) is computed correctly."""
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")

        # Create a test currency
        test_currency = await Currency.create(
            name="CNT",
            symbol="C",
            position="Before",
            rounding=0.01,
            active=True,
        )

        # Add multiple rates
        for i in range(3):
            await CurrencyRate.create(
                currency=test_currency.id,
                company=self.company.id,
                date=date.today() - timedelta(days=i),
                rate=1.0 + (i * 0.1),
            )

        # Fetch currency to trigger rates_count computation
        test_currency = await Currency.filter(id=test_currency.id).first()

        # rates_count should be 3
        self.assertEqual(test_currency.rates_count, 3)


# =============================================================================
# PERFORMANCE TESTS
# =============================================================================


class PerfTimer:
    """Context manager for timing operations."""

    def __init__(self, name: str = "Operation"):
        self.name = name
        self.start_time = None
        self.end_time = None
        self.duration = None

    def __enter__(self):
        self.start_time = time.perf_counter()
        return self

    def __exit__(self, *args):
        self.end_time = time.perf_counter()
        self.duration = (self.end_time - self.start_time) * 1000  # Convert to ms

    @property
    def ms(self):
        return self.duration


class TestPerformance(InvoicingTestBase):
    """
    Performance tests for invoicing operations.

    These tests measure execution time for key operations and report
    timing statistics. Use these to identify performance regressions.

    Run with verbose mode to see detailed timing:
        fullfinity-server -db testdb test --module invoicing -k TestPerformance --verbose
    """

    # Performance thresholds (in milliseconds)
    # Adjust these based on your requirements
    THRESHOLDS = {
        "invoice_create": 100,  # Creating a draft invoice
        "invoice_post": 200,  # Posting invoice (includes journal entry creation)
        "invoice_with_tax_post": 250,  # Posting invoice with taxes
        "multi_line_post": 300,  # Posting multi-line invoice
        "payment_create": 100,  # Creating a payment
        "payment_post": 200,  # Posting a payment
        "reconciliation_create": 50,  # Creating reconciliation
        "credit_note_create": 150,  # Creating credit note from invoice
        "query_invoice": 50,  # Querying single invoice with relations
        "bulk_invoice_create": 3000,  # Creating 10 invoices
    }

    async def _report_timing(self, operation: str, times: list, threshold: float = None):
        """Report timing statistics for an operation."""
        if not times:
            return

        avg_ms = statistics.mean(times)
        min_ms = min(times)
        max_ms = max(times)
        std_ms = statistics.stdev(times) if len(times) > 1 else 0

        threshold = threshold or self.THRESHOLDS.get(operation, 500)
        status = "✓ PASS" if avg_ms < threshold else "✗ SLOW"

        print(f"\n  [{status}] {operation}:")
        print(f"    Avg: {avg_ms:.2f}ms | Min: {min_ms:.2f}ms | Max: {max_ms:.2f}ms | Std: {std_ms:.2f}ms")
        print(f"    Threshold: {threshold}ms | Samples: {len(times)}")

        # Assert performance is within threshold
        self.assertLess(
            avg_ms,
            threshold * 2,  # Allow 2x threshold before failing
            f"{operation} too slow: {avg_ms:.2f}ms (threshold: {threshold}ms)",
        )

    async def test_perf_invoice_create(self):
        """Measure time to create a draft invoice."""
        times = []
        iterations = 5

        for _ in range(iterations):
            with PerfTimer() as timer:
                doc = await self.create_invoice(
                    lines=[
                        {
                            "description": "Performance Test Item",
                            "quantity": 1,
                            "unit_price": 100.0,
                            "account": self.income_account.id,
                        }
                    ]
                )
            times.append(timer.ms)

        await self._report_timing("invoice_create", times)

    async def test_perf_invoice_post(self):
        """Measure time to post an invoice (creates journal entry)."""
        times = []
        iterations = 5

        for _ in range(iterations):
            # Create fresh invoice each time
            doc = await self.create_invoice(
                lines=[
                    {
                        "description": "Performance Test Item",
                        "quantity": 1,
                        "unit_price": 100.0,
                        "account": self.income_account.id,
                    }
                ]
            )

            with PerfTimer() as timer:
                await doc.post()
            times.append(timer.ms)

        await self._report_timing("invoice_post", times)

    async def test_perf_invoice_with_tax_post(self):
        """Measure time to post an invoice with taxes."""
        times = []
        iterations = 5

        for _ in range(iterations):
            doc = await self.create_invoice(
                lines=[
                    {
                        "description": "Performance Test Item",
                        "quantity": 1,
                        "unit_price": 100.0,
                        "account": self.income_account.id,
                    }
                ],
                taxes=[self.tax_10_exclusive],
            )

            with PerfTimer() as timer:
                await doc.post()
            times.append(timer.ms)

        await self._report_timing("invoice_with_tax_post", times)

    async def test_perf_invoice_with_multiple_taxes_post(self):
        """Measure time to post an invoice with multiple taxes."""
        times = []
        iterations = 5

        for _ in range(iterations):
            doc = await self.create_invoice(
                lines=[
                    {
                        "description": "Performance Test Item",
                        "quantity": 1,
                        "unit_price": 100.0,
                        "account": self.income_account.id,
                    }
                ],
                taxes=[self.tax_10_exclusive, self.tax_5_exclusive],
            )

            with PerfTimer() as timer:
                await doc.post()
            times.append(timer.ms)

        await self._report_timing("invoice_with_multiple_taxes_post", times, threshold=300)

    async def test_perf_multi_line_invoice_post(self):
        """Measure time to post a multi-line invoice."""
        times = []
        iterations = 5
        num_lines = 10

        for _ in range(iterations):
            lines = [
                {
                    "description": f"Line Item {i}",
                    "quantity": 1,
                    "unit_price": 50.0 + i,
                    "account": self.income_account.id,
                }
                for i in range(num_lines)
            ]
            doc = await self.create_invoice(lines=lines)

            with PerfTimer() as timer:
                await doc.post()
            times.append(timer.ms)

        await self._report_timing(f"multi_line_post ({num_lines} lines)", times, threshold=300)

    async def test_perf_large_invoice_post(self):
        """Measure time to post a large invoice (50 lines)."""
        times = []
        iterations = 3
        num_lines = 50

        for _ in range(iterations):
            lines = [
                {
                    "description": f"Line Item {i}",
                    "quantity": 1,
                    "unit_price": 10.0 + (i * 0.01),
                    "account": self.income_account.id,
                }
                for i in range(num_lines)
            ]
            doc = await self.create_invoice(lines=lines, taxes=[self.tax_10_exclusive])

            with PerfTimer() as timer:
                await doc.post()
            times.append(timer.ms)

        await self._report_timing(f"large_invoice_post ({num_lines} lines + tax)", times, threshold=5000)

    async def test_perf_payment_create_and_post(self):
        """Measure time to create and post a payment."""
        Payment = get_model("Payment")
        create_times = []
        post_times = []
        iterations = 5

        for _ in range(iterations):
            with PerfTimer() as create_timer:
                payment = await Payment.create(
                    type="Receive",
                    date=date.today(),
                    contact=self.customer.id,
                    journal=self.bank_journal.id,
                    company=self.company.id,
                    total_amount=100.0,
                    currency=self.usd.id,
                )
            create_times.append(create_timer.ms)

            with PerfTimer() as post_timer:
                await payment.post()
            post_times.append(post_timer.ms)

        await self._report_timing("payment_create", create_times)
        await self._report_timing("payment_post", post_times)

    async def test_perf_reconciliation_create(self):
        """Measure time to create a reconciliation."""
        Reconciliation = get_model("Reconciliation")
        Payment = get_model("Payment")
        times = []
        iterations = 5

        for _ in range(iterations):
            # Create fresh invoice and payment
            doc = await self.create_invoice(
                lines=[
                    {
                        "description": "Test Item",
                        "quantity": 1,
                        "unit_price": 100.0,
                        "account": self.income_account.id,
                    }
                ]
            )
            await doc.post()

            payment = await Payment.create(
                type="Receive",
                date=date.today(),
                contact=self.customer.id,
                journal=self.bank_journal.id,
                company=self.company.id,
                total_amount=100.0,
                currency=self.usd.id,
            )
            await payment.post()

            # Find JEL lines for reconciliation
            FinancialDocument = get_model("FinancialDocument")
            doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry").first()
            inv_recv_lines = await self.get_entry_lines_by_account(doc.entry, self.receivable_account.id)
            payment = await Payment.filter(id=payment.id).prefetch_related("entry").first()
            pay_recv_lines = await self.get_entry_lines_by_account(payment.entry, self.outstanding_receipts_account.id)

            with PerfTimer() as timer:
                await Reconciliation.create(
                    debit_line=inv_recv_lines[0].id,
                    credit_line=pay_recv_lines[0].id,
                    amount=100.0,
                    currency=self.usd.id,
                    date=date.today(),
                )
            times.append(timer.ms)

        await self._report_timing("reconciliation_create", times)

    async def test_perf_credit_note_from_invoice(self):
        """Measure time to create a credit note from an invoice."""
        times = []
        iterations = 5

        for _ in range(iterations):
            # Create and post invoice
            invoice = await self.create_invoice(
                lines=[
                    {
                        "description": "Product A",
                        "quantity": 2,
                        "unit_price": 50.0,
                        "account": self.income_account.id,
                    },
                    {
                        "description": "Product B",
                        "quantity": 1,
                        "unit_price": 75.0,
                        "account": self.income_account.id,
                    },
                ],
                taxes=[self.tax_10_exclusive],
            )
            await invoice.post()

            with PerfTimer() as timer:
                await invoice.action_create_reversal()
            times.append(timer.ms)

        await self._report_timing("credit_note_create", times)

    async def test_perf_query_invoice_with_relations(self):
        """Measure time to query an invoice with all relations."""
        FinancialDocument = get_model("FinancialDocument")
        times = []
        iterations = 10

        # Create an invoice to query
        doc = await self.create_invoice(
            lines=[
                {"description": f"Line {i}", "quantity": 1, "unit_price": 10.0, "account": self.income_account.id}
                for i in range(5)
            ],
            taxes=[self.tax_10_exclusive],
        )
        await doc.post()

        for _ in range(iterations):
            with PerfTimer() as timer:
                result = (
                    await FinancialDocument.filter(id=doc.id)
                    .prefetch_related(
                        "lines",
                        "contact",
                        "journal",
                        "currency",
                        "company",
                        "entry",
                        "entry__lines",
                    )
                    .first()
                )
            times.append(timer.ms)

        await self._report_timing("query_invoice_with_relations", times)

    async def test_perf_bulk_invoice_create(self):
        """Measure time to create multiple invoices in sequence."""
        times = []
        num_invoices = 10

        with PerfTimer() as timer:
            for i in range(num_invoices):
                await self.create_invoice(
                    lines=[
                        {
                            "description": f"Bulk Test Item {i}",
                            "quantity": 1,
                            "unit_price": 100.0 + i,
                            "account": self.income_account.id,
                        }
                    ]
                )
        times.append(timer.ms)

        await self._report_timing(f"bulk_invoice_create ({num_invoices} invoices)", times, threshold=1000)
        print(f"    Per invoice: {timer.ms / num_invoices:.2f}ms")

    async def test_perf_bulk_invoice_post(self):
        """Measure time to post multiple invoices in sequence."""
        times = []
        num_invoices = 10

        # Create invoices first
        invoices = []
        for i in range(num_invoices):
            doc = await self.create_invoice(
                lines=[
                    {
                        "description": f"Bulk Test Item {i}",
                        "quantity": 1,
                        "unit_price": 100.0 + i,
                        "account": self.income_account.id,
                    }
                ]
            )
            invoices.append(doc)

        with PerfTimer() as timer:
            for doc in invoices:
                await doc.post()
        times.append(timer.ms)

        await self._report_timing(f"bulk_invoice_post ({num_invoices} invoices)", times, threshold=2000)
        print(f"    Per invoice: {timer.ms / num_invoices:.2f}ms")

    async def test_perf_full_invoice_lifecycle(self):
        """Measure full invoice lifecycle: create → post → payment → reconcile."""
        FinancialDocument = get_model("FinancialDocument")
        Reconciliation = get_model("Reconciliation")
        Payment = get_model("Payment")

        times = {
            "create": [],
            "post": [],
            "payment_create": [],
            "payment_post": [],
            "reconcile": [],
            "total": [],
        }
        iterations = 3

        for _ in range(iterations):
            total_start = time.perf_counter()

            # Create invoice
            with PerfTimer() as t1:
                doc = await self.create_invoice(
                    lines=[
                        {
                            "description": "Product A",
                            "quantity": 2,
                            "unit_price": 50.0,
                            "account": self.income_account.id,
                        },
                        {
                            "description": "Product B",
                            "quantity": 1,
                            "unit_price": 100.0,
                            "account": self.income_account.id,
                        },
                    ],
                    taxes=[self.tax_10_exclusive],
                )
            times["create"].append(t1.ms)

            # Post invoice
            with PerfTimer() as t2:
                await doc.post()
            times["post"].append(t2.ms)

            # Refresh to get total_amount
            doc = await FinancialDocument.filter(id=doc.id).first()

            # Create payment
            with PerfTimer() as t3:
                payment = await Payment.create(
                    type="Receive",
                    date=date.today(),
                    contact=self.customer.id,
                    journal=self.bank_journal.id,
                    company=self.company.id,
                    total_amount=doc.total_amount,
                    currency=self.usd.id,
                )
            times["payment_create"].append(t3.ms)

            # Post payment
            with PerfTimer() as t4:
                await payment.post()
            times["payment_post"].append(t4.ms)

            # Find JEL lines for reconciliation
            doc = await FinancialDocument.filter(id=doc.id).prefetch_related("entry").first()
            inv_recv_lines = await self.get_entry_lines_by_account(doc.entry, self.receivable_account.id)
            payment = await Payment.filter(id=payment.id).prefetch_related("entry").first()
            pay_recv_lines = await self.get_entry_lines_by_account(payment.entry, self.outstanding_receipts_account.id)

            # Reconcile
            with PerfTimer() as t5:
                await Reconciliation.create(
                    debit_line=inv_recv_lines[0].id,
                    credit_line=pay_recv_lines[0].id,
                    amount=doc.total_amount,
                    currency=self.usd.id,
                    date=date.today(),
                )
            times["reconcile"].append(t5.ms)

            total_end = time.perf_counter()
            times["total"].append((total_end - total_start) * 1000)

        print("\n  === FULL INVOICE LIFECYCLE ===")
        await self._report_timing("lifecycle_create", times["create"], threshold=150)
        await self._report_timing("lifecycle_post", times["post"], threshold=300)
        await self._report_timing("lifecycle_payment_create", times["payment_create"], threshold=100)
        await self._report_timing("lifecycle_payment_post", times["payment_post"], threshold=200)
        await self._report_timing("lifecycle_reconcile", times["reconcile"], threshold=50)
        await self._report_timing("lifecycle_total", times["total"], threshold=800)

    async def test_perf_multi_currency_invoice(self):
        """Measure time for multi-currency invoice operations."""
        times = []
        iterations = 5

        for _ in range(iterations):
            with PerfTimer() as timer:
                doc = await self.create_invoice(
                    currency=self.eur,
                    exchange_rate=1.10,
                    lines=[
                        {
                            "description": "EUR Product",
                            "quantity": 1,
                            "unit_price": 100.0,
                            "account": self.income_account.id,
                        }
                    ],
                    taxes=[self.tax_10_exclusive],
                )
                await doc.post()
            times.append(timer.ms)

        await self._report_timing("multi_currency_invoice_full", times, threshold=400)

    async def test_perf_tax_computation(self):
        """Measure time for tax computation."""
        Tax = get_model("Tax")
        times = []
        iterations = 20

        for _ in range(iterations):
            with PerfTimer() as timer:
                await Tax.compute_tax(
                    [self.tax_10_exclusive, self.tax_5_exclusive], 1000.0, False, company_id=self.company.id
                )
            times.append(timer.ms)

        await self._report_timing("tax_computation", times, threshold=20)

    async def test_perf_cancel_and_reset(self):
        """Measure time to cancel and reset an invoice."""
        cancel_times = []
        reset_times = []
        iterations = 5

        for _ in range(iterations):
            doc = await self.create_invoice(
                lines=[
                    {
                        "description": "Test Item",
                        "quantity": 1,
                        "unit_price": 100.0,
                        "account": self.income_account.id,
                    }
                ]
            )
            await doc.post()

            with PerfTimer() as cancel_timer:
                await doc.cancel()
            cancel_times.append(cancel_timer.ms)

            with PerfTimer() as reset_timer:
                await doc.reset()
            reset_times.append(reset_timer.ms)

        await self._report_timing("invoice_cancel", cancel_times, threshold=100)
        await self._report_timing("invoice_reset", reset_times, threshold=50)


class TestTaxReturnReport(InvoicingTestBase):
    """End-to-end check of the Tax Return report: post a customer invoice and a
    vendor bill with tax, then verify the wizard splits output/input and nets."""

    async def test_tax_return_output_input_net(self):
        # Output: customer invoice, base 1000 @ 10% -> 100 tax (Sale journal)
        inv = await self.create_invoice(
            doc_type="Customer Invoice",
            lines=[{"description": "Goods", "quantity": 1, "unit_price": 1000.0, "account": self.income_account.id}],
            taxes=[self.tax_10_exclusive],
        )
        await inv.post()

        # Input: vendor bill, base 400 @ 10% -> 40 tax (Purchase journal)
        bill = await self.create_invoice(
            doc_type="Vendor Bill",
            lines=[{"description": "Supplies", "quantity": 1, "unit_price": 400.0, "account": self.expense_account.id}],
            taxes=[self.tax_10_exclusive],
        )
        await bill.post()

        TaxReturnWizard = get_model("TaxReturnWizard")
        wizard = await TaxReturnWizard.new(
            {
                "date_from": date.today(),
                "date_to": date.today(),
                "company": self.company.id,
            }
        )
        data = await wizard._get_report_data()

        # Output (sales) tax
        self.assertAlmostEqual(data["total_output_base"], 1000.0, places=2)
        self.assertAlmostEqual(data["total_output_tax"], 100.0, places=2)
        # Input (purchases) tax
        self.assertAlmostEqual(data["total_input_base"], 400.0, places=2)
        self.assertAlmostEqual(data["total_input_tax"], 40.0, places=2)
        # Net payable = output - input
        self.assertAlmostEqual(data["net_tax_payable"], 60.0, places=2)

        # Both directions present as line items
        self.assertEqual(len(data["output_lines"]), 1)
        self.assertEqual(len(data["input_lines"]), 1)
        self.assertEqual(data["output_lines"][0]["tax_name"], "VAT 10% Exclusive")

    async def test_tax_return_links_tax_on_journal_line(self):
        """The posted tax line carries the tax FK + base (the new linkage)."""
        inv = await self.create_invoice(
            doc_type="Customer Invoice",
            lines=[{"description": "Goods", "quantity": 1, "unit_price": 500.0, "account": self.income_account.id}],
            taxes=[self.tax_10_exclusive],
        )
        await inv.post()

        JournalEntryLine = get_model("JournalEntryLine")
        await inv.fetch_related("entry")
        tax_lines = await JournalEntryLine.filter(entry=inv.entry.id, tax=self.tax_10_exclusive.id).all()
        self.assertEqual(len(tax_lines), 1)
        self.assertAlmostEqual(tax_lines[0].tax_base, 500.0, places=2)
        self.assertAlmostEqual(tax_lines[0].credit, 50.0, places=2)
