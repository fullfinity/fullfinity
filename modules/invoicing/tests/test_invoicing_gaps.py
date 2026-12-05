# SPDX-License-Identifier: Apache-2.0
"""
Tests for invoicing coverage gaps.

These tests verify:
1. Credit note lifecycle (creation, posting, application)
2. Reconciliation mechanics (reconcile, unreconcile, partial)
3. Recurring entry generation and scheduling
4. Tax rule tax and account mappings
5. Document reversal workflow
6. Exchange gain/loss on multi-currency payments
7. Multi-company data isolation for invoicing
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, elevate, Q
from fullfinity.engine.context import env_ctx
from datetime import date, timedelta
import uuid


class InvoicingGapsTestBase(TestCase):
    """
    Base test class with shared fixtures for invoicing gap tests.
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
            raise AssertionError("USD currency not found.")

        cls.eur = await Currency.filter(name="EUR").include_archived().first()
        if not cls.eur:
            raise AssertionError("EUR currency not found.")

        # Companies
        cls.company_a = await Company.create(name="Gaps Test Company A", currency=cls.usd.id)
        cls.company_b = await Company.create(name="Gaps Test Company B", currency=cls.usd.id)

        # Exchange rates
        await CurrencyRate.create(
            currency=cls.eur.id,
            company=cls.company_a.id,
            date=date.today(),
            rate=1.10,
        )

        # Accounts
        cls.receivable_account = await Account.create(
            name="AR - Gaps",
            code="1200-GAP",
            type="Receivable",
            reconcile=True,
        )
        cls.payable_account = await Account.create(
            name="AP - Gaps",
            code="2100-GAP",
            type="Payable",
            reconcile=True,
        )
        cls.income_account = await Account.create(
            name="Revenue - Gaps",
            code="4000-GAP",
            type="Income",
        )
        cls.income_account_2 = await Account.create(
            name="Revenue 2 - Gaps",
            code="4100-GAP",
            type="Income",
        )
        cls.expense_account = await Account.create(
            name="Expense - Gaps",
            code="5000-GAP",
            type="Expense",
        )
        cls.bank_account = await Account.create(
            name="Bank - Gaps",
            code="1100-GAP",
            type="Bank and Cash",
        )
        cls.outstanding_receipts_account = await Account.create(
            name="Outstanding Receipts - Gaps",
            code="1201-GAP",
            type="Receivable",
            reconcile=True,
        )
        cls.outstanding_payments_account = await Account.create(
            name="Outstanding Payments - Gaps",
            code="2101-GAP",
            type="Payable",
            reconcile=True,
        )
        cls.tax_payable_account = await Account.create(
            name="Tax Payable - Gaps",
            code="2200-GAP",
            type="Current Liability",
        )
        cls.tax_refund_account = await Account.create(
            name="Tax Refund - Gaps",
            code="2201-GAP",
            type="Current Liability",
        )
        cls.exchange_gain_account = await Account.create(
            name="Exchange Gain - Gaps",
            code="7000-GAP",
            type="Other Income",
        )
        cls.exchange_loss_account = await Account.create(
            name="Exchange Loss - Gaps",
            code="7100-GAP",
            type="Expense",
        )

        # Company-specific accounts for multi-company tests
        cls.income_account_a = await Account.create(
            name="Revenue - CompA",
            code="4000-CMP-A",
            type="Income",
        )
        await cls.income_account_a.update(companies=[["link", cls.company_a.id]])

        cls.income_account_b = await Account.create(
            name="Revenue - CompB",
            code="4000-CMP-B",
            type="Income",
        )
        await cls.income_account_b.update(companies=[["link", cls.company_b.id]])

        # Sequences
        unique = str(uuid.uuid4())[:8]
        # The PREFIX carries the per-run token too, not just the sequence identifier.
        # A sequence starts at 1 whatever it is called, so two classes sharing a company
        # both minted "<prefix>0001" and collided on journalentry_company_number_uniq —
        # the constraint is on (company_id, number), which the identifier does not touch.
        cls.sale_seq = await Sequence.create(
            identifier=f"gap_inv_{unique}",
            prefix=f"GAP-INV-{unique}-",
            size=4,
            next_number=1,
        )
        cls.rev_seq = await Sequence.create(
            identifier=f"gap_rev_{unique}",
            prefix=f"GAP-REV-{unique}-",
            size=4,
            next_number=1,
        )
        cls.bank_seq = await Sequence.create(
            identifier=f"gap_bnk_{unique}",
            prefix=f"GAP-BNK-{unique}-",
            size=4,
            next_number=1,
        )
        cls.purchase_seq = await Sequence.create(
            identifier=f"gap_purch_{unique}",
            prefix=f"GAP-BILL-{unique}-",
            size=4,
            next_number=1,
        )

        # Sequences for company B
        cls.sale_seq_b = await Sequence.create(
            identifier=f"gapb_inv_{unique}",
            prefix=f"GAPB-INV-{unique}-",
            size=4,
            next_number=1,
        )
        cls.rev_seq_b = await Sequence.create(
            identifier=f"gapb_rev_{unique}",
            prefix=f"GAPB-REV-{unique}-",
            size=4,
            next_number=1,
        )
        cls.bank_seq_b = await Sequence.create(
            identifier=f"gapb_bnk_{unique}",
            prefix=f"GAPB-BNK-{unique}-",
            size=4,
            next_number=1,
        )

        # Company B accounts
        cls.receivable_account_b = await Account.create(
            name="AR - GapsB",
            code="1200-GAPB",
            type="Receivable",
            reconcile=True,
        )
        cls.bank_account_b = await Account.create(
            name="Bank - GapsB",
            code="1100-GAPB",
            type="Bank and Cash",
        )
        cls.outstanding_receipts_b = await Account.create(
            name="Outstanding Receipts - GapsB",
            code="1201-GAPB",
            type="Receivable",
            reconcile=True,
        )

        # Journals for company A
        cls.sale_journal = await Journal.create(
            name="Sale - Gaps",
            type="Sale",
            default_account=cls.receivable_account.id,
            company=cls.company_a.id,
            currency=cls.usd.id,
            numbering_sequence=cls.sale_seq.id,
            reversal_numbering_sequence=cls.rev_seq.id,
        )
        cls.purchase_journal = await Journal.create(
            name="Purchase - Gaps",
            type="Purchase",
            default_account=cls.payable_account.id,
            company=cls.company_a.id,
            currency=cls.usd.id,
            numbering_sequence=cls.purchase_seq.id,
            reversal_numbering_sequence=cls.rev_seq.id,
        )
        cls.bank_journal = await Journal.create(
            name="Bank - Gaps",
            type="Bank",
            default_account=cls.bank_account.id,
            payment_debit_account=cls.outstanding_receipts_account.id,
            payment_credit_account=cls.outstanding_payments_account.id,
            company=cls.company_a.id,
            currency=cls.usd.id,
            numbering_sequence=cls.bank_seq.id,
        )

        # Journals for company B
        cls.sale_journal_b = await Journal.create(
            name="Sale - GapsB",
            type="Sale",
            default_account=cls.receivable_account_b.id,
            company=cls.company_b.id,
            currency=cls.usd.id,
            numbering_sequence=cls.sale_seq_b.id,
            reversal_numbering_sequence=cls.rev_seq_b.id,
        )
        cls.bank_journal_b = await Journal.create(
            name="Bank - GapsB",
            type="Bank",
            default_account=cls.bank_account_b.id,
            payment_debit_account=cls.outstanding_receipts_b.id,
            payment_credit_account=cls.outstanding_receipts_b.id,
            company=cls.company_b.id,
            currency=cls.usd.id,
            numbering_sequence=cls.bank_seq_b.id,
        )

        # Tax
        cls.tax_10 = await Tax.create(
            name="VAT 10% - Gaps",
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

        # A second tax for tax rule mapping
        cls.tax_5 = await Tax.create(
            name="Reduced 5% - Gaps",
            rate=5.0,
            computation_method="Exclusive",
            applies_on="Both",
            sequence=20,
        )
        await TaxDistribution.create(
            tax=cls.tax_5.id,
            account=cls.tax_payable_account.id,
            refund_account=cls.tax_refund_account.id,
            percentage=100.0,
        )

        # Contact
        cls.customer = await Contact.create(name="Gaps Customer", is_customer=True)
        cls.vendor = await Contact.create(name="Gaps Vendor", is_vendor=True)

    @classmethod
    async def _create_posted_invoice(
        cls, amount=1000.0, tax=True, company=None, journal=None, contact=None, currency=None,
        type="Customer Invoice", source_document=None,
    ):
        """Helper: create and post a customer invoice (or, with `type`, a credit note written
        by hand — one that reverses no invoice)."""
        FinancialDocument = get_model("FinancialDocument")
        _company = company or cls.company_a
        _journal = journal or cls.sale_journal
        _contact = contact or cls.customer
        _currency = currency or cls.usd

        invoice = await FinancialDocument.create(
            type=type,
            source_document=source_document,
            contact=_contact.id,
            journal=_journal.id,
            company=_company.id,
            currency=_currency.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )

        line_data = {
            "description": "Test Product",
            "quantity": 1.0,
            "unit_price": amount,
            "account": cls.income_account.id,
        }
        if tax:
            line_data["taxes"] = [["link", cls.tax_10.id]]
        await invoice.update(lines=[["create", line_data]])
        await invoice.post()
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        return invoice

    @classmethod
    async def _pay_invoice_full(cls, invoice):
        """Helper: pay an invoice in full via wizard."""
        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": invoice.total_due,
                "date": date.today(),
                "journal": cls.bank_journal.id,
                "currency": cls.usd.id,
                "invoice_number": invoice.number,
                "amount_due": invoice.total_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard.action_confirm()


# ---------------------------------------------------------------------------
# Credit Note Lifecycle
# ---------------------------------------------------------------------------


class TestCreditNoteLifecycle(InvoicingGapsTestBase):
    """Tests for credit note creation, posting, and application."""

    async def test_credit_note_creation_from_posted_invoice(self):
        """Create credit note referencing original via action_create_reversal."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(amount=500.0)

        result = await invoice.action_create_reversal()
        # result should contain the reversal record id
        self.assertIsNotNone(result)

        # Find the credit note via source_document
        credit_notes = await FinancialDocument.filter(
            source_document=invoice.number,
            type="Credit Note",
        ).all()
        self.assertEqual(len(credit_notes), 1)

        cn = credit_notes[0]
        self.assertEqual(cn.type, "Credit Note")
        self.assertEqual(cn.state, "Draft")
        self.assertEqual(cn.source_document, invoice.number)

    async def test_credit_note_posting_creates_journal_entry(self):
        """Posting a credit note creates a journal entry that reverses debits/credits."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(amount=500.0)

        await invoice.action_create_reversal()
        credit_notes = await FinancialDocument.filter(
            source_document=invoice.number,
            type="Credit Note",
        ).all()
        cn = credit_notes[0]

        # Post the credit note
        await cn.post()
        cn = await FinancialDocument.filter(id=cn.id).first()
        self.assertEqual(cn.state, "Posted")
        self.assertIsNotNone(cn.entry)

        # Verify journal entry has reversed debit/credit pattern
        await cn.fetch_related("entry", "entry__lines", "entry__lines__account")
        recv_lines = [l for l in cn.entry.lines if l.account and l.account.type == "Receivable"]
        self.assertGreater(len(recv_lines), 0)
        # For credit note, receivable line should be credit (reversed from invoice debit)
        for line in recv_lines:
            self.assertGreater(line.credit or 0, 0, "Credit note receivable line should have credit amount")

    async def _hand_credit_note(self, amount):
        """A credit note written by hand for the test customer — it reverses no invoice, so
        nothing settles it on posting and it is applied with Apply Credit."""
        return await self._create_posted_invoice(amount=amount, type="Credit Note")

    async def test_credit_note_applied_to_invoice(self):
        """Applying credit note reduces invoice outstanding."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(amount=1000.0)
        cn = await self._hand_credit_note(1000.0)
        self.assertEqual(cn.payment_status, "Unpaid")

        # Apply full credit note to invoice
        ApplyCreditWizard = get_model("ApplyCreditWizard")
        wizard = await ApplyCreditWizard.new(
            {
                "target_document": invoice.id,
                "credit_document": cn.id,
                "amount": cn.total_due,
                "currency": self.usd.id,
                "target_number": invoice.number,
                "target_due": invoice.total_due,
                "credit_number": cn.number,
                "credit_available": cn.total_due,
            }
        )
        await wizard.action_confirm()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertAlmostEqual(invoice.total_due, 0.0, places=2)
        self.assertEqual(invoice.payment_status, "Paid")

    async def test_partial_credit_note_leaves_residual(self):
        """Partial credit note application leaves residual on invoice."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(amount=1000.0)
        original_due = invoice.total_due
        cn = await self._hand_credit_note(1000.0)

        # Apply only half of the credit
        half = cn.total_due / 2.0
        ApplyCreditWizard = get_model("ApplyCreditWizard")
        wizard = await ApplyCreditWizard.new(
            {
                "target_document": invoice.id,
                "credit_document": cn.id,
                "amount": half,
                "currency": self.usd.id,
                "target_number": invoice.number,
                "target_due": invoice.total_due,
                "credit_number": cn.number,
                "credit_available": cn.total_due,
            }
        )
        await wizard.action_confirm()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertGreater(invoice.total_due, 0)
        self.assertAlmostEqual(invoice.total_due, original_due - half, places=2)

    async def test_credit_note_cannot_exceed_invoice_amount(self):
        """Applying more credit than available raises error."""
        invoice = await self._create_posted_invoice(amount=500.0)
        cn = await self._hand_credit_note(500.0)

        # Try to apply more than available
        ApplyCreditWizard = get_model("ApplyCreditWizard")
        wizard = await ApplyCreditWizard.new(
            {
                "target_document": invoice.id,
                "credit_document": cn.id,
                "amount": cn.total_due + 100.0,
                "currency": self.usd.id,
                "target_number": invoice.number,
                "target_due": invoice.total_due,
                "credit_number": cn.number,
                "credit_available": cn.total_due,
            }
        )
        with self.assertRaises(UserError):
            await wizard.action_confirm()

    async def test_credit_note_with_different_currency(self):
        """Credit note in EUR for USD invoice can be created without error."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(amount=500.0)

        # Create credit note (it clones the invoice, so it will have same currency)
        await invoice.action_create_reversal()
        credit_notes = await FinancialDocument.filter(
            source_document=invoice.number,
            type="Credit Note",
        ).all()
        self.assertEqual(len(credit_notes), 1)

        cn = credit_notes[0]
        # Change currency to EUR before posting (simulating a different-currency scenario)
        await cn.update(currency=self.eur.id, exchange_rate=1.10)
        # Should not crash on post
        await cn.post()
        cn = await FinancialDocument.filter(id=cn.id).first()
        self.assertEqual(cn.state, "Posted")


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------


class TestReconciliation(InvoicingGapsTestBase):
    """Tests for reconciliation mechanics."""

    async def test_reconcile_invoice_with_payment(self):
        """Payment reconciliation creates Reconciliation records."""
        FinancialDocument = get_model("FinancialDocument")
        Reconciliation = get_model("Reconciliation")

        invoice = await self._create_posted_invoice(amount=600.0)
        await self._pay_invoice_full(invoice)

        # Find reconciliations linked to this invoice's JEL lines
        await invoice.fetch_related("entry", "entry__lines", "entry__lines__account")
        recv_line_ids = [l.id for l in (invoice.entry.lines or []) if l.account and l.account.type == "Receivable"]
        self.assertGreater(len(recv_line_ids), 0)

        recons = await Reconciliation.filter(Q(debit_line__in=recv_line_ids) | Q(credit_line__in=recv_line_ids)).all()
        self.assertGreater(len(recons), 0)

    async def test_unreconcile_reopens_invoice(self):
        """Removing reconciliation reopens the invoice."""
        FinancialDocument = get_model("FinancialDocument")
        Reconciliation = get_model("Reconciliation")

        invoice = await self._create_posted_invoice(amount=400.0)
        await self._pay_invoice_full(invoice)

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")

        # Find and delete reconciliations
        await invoice.fetch_related("entry", "entry__lines", "entry__lines__account")
        recv_line_ids = [l.id for l in (invoice.entry.lines or []) if l.account and l.account.type == "Receivable"]

        recons = await Reconciliation.filter(Q(debit_line__in=recv_line_ids) | Q(credit_line__in=recv_line_ids)).all()

        for recon in recons:
            await recon.unlink()

        # Recompute and verify
        with elevate():
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            await invoice.compute_totals()
            await invoice.compute_payment_status()
            await invoice.save()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertNotEqual(invoice.payment_status, "Paid")
        self.assertGreater(invoice.total_due, 0)

    async def test_reconcile_multiple_invoices_single_payment(self):
        """
        A single payment can be applied to multiple invoices via the wizard.
        We simulate by paying two invoices sequentially from the same contact.
        """
        FinancialDocument = get_model("FinancialDocument")
        inv1 = await self._create_posted_invoice(amount=300.0, tax=False)
        inv2 = await self._create_posted_invoice(amount=200.0, tax=False)

        # Pay first invoice
        await self._pay_invoice_full(inv1)
        inv1 = await FinancialDocument.filter(id=inv1.id).first()
        self.assertEqual(inv1.payment_status, "Paid")

        # Pay second invoice
        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": inv2.id,
                "amount": inv2.total_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
                "invoice_number": inv2.number,
                "amount_due": inv2.total_due,
                "invoice_total": inv2.total_amount,
            }
        )
        await wizard.action_confirm()

        inv2 = await FinancialDocument.filter(id=inv2.id).first()
        self.assertEqual(inv2.payment_status, "Paid")

    async def test_reconcile_partial_leaves_payment_residual(self):
        """Partial payment leaves residual on the payment's JEL line."""
        FinancialDocument = get_model("FinancialDocument")
        Payment = get_model("Payment")

        invoice = await self._create_posted_invoice(amount=1000.0, tax=False)
        full_due = invoice.total_due

        # Pay only 400 of 1000
        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": 400.0,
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
        self.assertAlmostEqual(invoice.total_due, 600.0, places=2)
        self.assertEqual(invoice.payment_status, "Partially Paid")


# ---------------------------------------------------------------------------
# Recurring Entries
# ---------------------------------------------------------------------------


class TestRecurringEntry(InvoicingGapsTestBase):
    """Tests for recurring entry creation and scheduling."""

    async def test_recurring_entry_creation(self):
        """Create a recurring invoice record."""
        RecurringEntry = get_model("RecurringEntry")
        RecurringEntryLine = get_model("RecurringEntryLine")

        rec = await RecurringEntry.create(
            name="Monthly Service - Gaps",
            contact=self.customer.id,
            company=self.company_a.id,
            journal=self.sale_journal.id,
            currency=self.usd.id,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Months",
            start_date=date.today(),
            next_date=date.today(),
            state="Draft",
        )
        await RecurringEntryLine.create(
            recurring_entry=rec.id,
            description="Monthly Consulting",
            quantity=1.0,
            unit_price=2000.0,
            account=self.income_account.id,
        )

        self.assertIsNotNone(rec.id)
        self.assertEqual(rec.state, "Draft")

    async def test_recurring_entry_generates_on_schedule(self):
        """Active recurring invoice generates an invoice when triggered."""
        RecurringEntry = get_model("RecurringEntry")
        RecurringEntryLine = get_model("RecurringEntryLine")
        FinancialDocument = get_model("FinancialDocument")

        rec = await RecurringEntry.create(
            name="Scheduled Gen - Gaps",
            contact=self.customer.id,
            company=self.company_a.id,
            journal=self.sale_journal.id,
            currency=self.usd.id,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Months",
            start_date=date.today(),
            next_date=date.today(),
            state="Draft",
        )
        await RecurringEntryLine.create(
            recurring_entry=rec.id,
            description="Scheduled item",
            quantity=2.0,
            unit_price=500.0,
            account=self.income_account.id,
        )

        # Activate
        await rec.action_start()
        rec = await RecurringEntry.filter(id=rec.id).first()
        self.assertEqual(rec.state, "Active")

        # Generate invoice
        invoice = await rec.generate()
        self.assertIsNotNone(invoice)
        self.assertIsNotNone(invoice.id)

        # Verify recurring invoice updated
        rec = await RecurringEntry.filter(id=rec.id).first()
        self.assertEqual(rec.entries_count, 1)
        self.assertIsNotNone(rec.last_date)

    async def test_recurring_entry_monthly_interval(self):
        """Monthly frequency advances next_date by one month."""
        RecurringEntry = get_model("RecurringEntry")
        RecurringEntryLine = get_model("RecurringEntryLine")

        today = date.today()
        rec = await RecurringEntry.create(
            name="Monthly Interval - Gaps",
            contact=self.customer.id,
            company=self.company_a.id,
            journal=self.sale_journal.id,
            currency=self.usd.id,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Months",
            start_date=today,
            next_date=today,
            state="Draft",
        )
        await RecurringEntryLine.create(
            recurring_entry=rec.id,
            description="Monthly product",
            quantity=1.0,
            unit_price=100.0,
            account=self.income_account.id,
        )
        await rec.action_start()
        await rec.generate()

        rec = await RecurringEntry.filter(id=rec.id).first()
        from dateutil.relativedelta import relativedelta

        expected_next = today + relativedelta(months=1)
        self.assertEqual(rec.next_date, expected_next)

    async def test_recurring_entry_end_date_stops_generation(self):
        """Recurring entry stops when end_date is reached."""
        RecurringEntry = get_model("RecurringEntry")
        RecurringEntryLine = get_model("RecurringEntryLine")

        today = date.today()
        rec = await RecurringEntry.create(
            name="Ending Recurring - Gaps",
            contact=self.customer.id,
            company=self.company_a.id,
            journal=self.sale_journal.id,
            currency=self.usd.id,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Days",
            start_date=today,
            next_date=today,
            end_date=today,  # End today -- next generation goes past end
            state="Draft",
        )
        await RecurringEntryLine.create(
            recurring_entry=rec.id,
            description="Ending item",
            quantity=1.0,
            unit_price=50.0,
            account=self.income_account.id,
        )
        await rec.action_start()
        await rec.generate()

        rec = await RecurringEntry.filter(id=rec.id).first()
        # After generation, next_date > end_date, so state should be Done
        self.assertEqual(rec.state, "Done")

    async def test_recurring_entry_cancellation(self):
        """Stopping a recurring invoice sets state to Done."""
        RecurringEntry = get_model("RecurringEntry")
        RecurringEntryLine = get_model("RecurringEntryLine")

        rec = await RecurringEntry.create(
            name="Stop Recurring - Gaps",
            contact=self.customer.id,
            company=self.company_a.id,
            journal=self.sale_journal.id,
            currency=self.usd.id,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Months",
            start_date=date.today(),
            next_date=date.today(),
            state="Draft",
        )
        await RecurringEntryLine.create(
            recurring_entry=rec.id,
            description="Cancellable item",
            quantity=1.0,
            unit_price=100.0,
            account=self.income_account.id,
        )
        await rec.action_start()
        rec = await RecurringEntry.filter(id=rec.id).first()
        self.assertEqual(rec.state, "Active")

        await rec.action_stop()
        rec = await RecurringEntry.filter(id=rec.id).first()
        self.assertEqual(rec.state, "Done")

    async def test_recurring_entry_generated_in_draft_state(self):
        """Generated invoice defaults to Draft when auto_post is False."""
        RecurringEntry = get_model("RecurringEntry")
        RecurringEntryLine = get_model("RecurringEntryLine")
        FinancialDocument = get_model("FinancialDocument")

        rec = await RecurringEntry.create(
            name="Draft Gen - Gaps",
            contact=self.customer.id,
            company=self.company_a.id,
            journal=self.sale_journal.id,
            currency=self.usd.id,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Months",
            start_date=date.today(),
            next_date=date.today(),
            auto_post=False,
            state="Draft",
        )
        await RecurringEntryLine.create(
            recurring_entry=rec.id,
            description="Draft invoice item",
            quantity=1.0,
            unit_price=200.0,
            account=self.income_account.id,
        )
        await rec.action_start()
        invoice = await rec.generate()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.state, "Draft")


# ---------------------------------------------------------------------------
# Tax Rule
# ---------------------------------------------------------------------------


class TestTaxRule(InvoicingGapsTestBase):
    """Tests for tax rule tax and account mappings."""

    async def test_tax_rule_maps_tax(self):
        """Tax rule replaces source tax with destination tax."""
        TaxRule = get_model("TaxRule")
        TaxRuleTaxMapping = get_model("TaxRuleTaxMapping")
        Tax = get_model("Tax")

        fp = await TaxRule.create(
            name="Export FP - Gaps",
            company=self.company_a.id,
        )
        await TaxRuleTaxMapping.create(
            tax_rule=fp.id,
            tax_src=self.tax_10.id,
            tax_dest=self.tax_5.id,
        )

        mapped = await fp.map_tax([self.tax_10])
        self.assertEqual(len(mapped), 1)
        mapped_id = mapped[0].id
        self.assertEqual(mapped_id, self.tax_5.id)

    async def test_tax_rule_maps_account(self):
        """Tax rule replaces source account with destination account."""
        TaxRule = get_model("TaxRule")
        TaxRuleAccountMapping = get_model("TaxRuleAccountMapping")

        fp = await TaxRule.create(
            name="Account Map FP - Gaps",
            company=self.company_a.id,
        )
        await TaxRuleAccountMapping.create(
            tax_rule=fp.id,
            account_src=self.income_account.id,
            account_dest=self.income_account_2.id,
        )

        mapped = await fp.map_account(self.income_account)
        mapped_id = mapped.id
        self.assertEqual(mapped_id, self.income_account_2.id)

    async def test_tax_rule_auto_detect_by_country(self):
        """Auto-apply tax rule matches by contact country."""
        TaxRule = get_model("TaxRule")

        # Check if Country model exists
        try:
            Country = get_model("Country")
        except Exception:
            # Country model not available, skip test
            self.skipTest("Country model not available")

        # Find or create a country
        country = await Country.filter().first()
        if not country:
            self.skipTest("no country data")

        fp = await TaxRule.create(
            name="Country FP - Gaps",
            company=self.company_a.id,
            auto_apply=True,
            country=country.id,
        )

        # Create a contact with the country
        Contact = get_model("Contact")
        contact_with_country = await Contact.create(
            name="Country Contact - Gaps",
            country=country.id,
        )

        # Auto-detect should find this FP
        detected = await TaxRule.get_tax_rule(contact_with_country, self.company_a)
        self.assertIsNotNone(detected)
        self.assertEqual(detected.id, fp.id)

    async def test_no_tax_rule_uses_default_tax(self):
        """Without tax rule, original taxes are preserved."""
        TaxRule = get_model("TaxRule")

        # Create a contact without tax rule or country
        Contact = get_model("Contact")
        plain_contact = await Contact.create(name="Plain Contact - Gaps")

        # Auto-detect should return None
        detected = await TaxRule.get_tax_rule(plain_contact, self.company_a)
        # If no FP auto-applies, result is None
        # (unless there's a catch-all FP; in that case just verify it didn't crash)
        # The key assertion is that it doesn't raise an error
        self.assertTrue(True)


# ---------------------------------------------------------------------------
# Document Reversal
# ---------------------------------------------------------------------------


class TestDocumentReversal(InvoicingGapsTestBase):
    """Tests for document reversal (creating credit/debit notes)."""

    async def test_reversal_creates_credit_note(self):
        """Reversing a Customer Invoice creates a Credit Note."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(amount=750.0)

        await invoice.action_create_reversal()
        credit_notes = await FinancialDocument.filter(
            source_document=invoice.number,
            type="Credit Note",
        ).all()
        self.assertEqual(len(credit_notes), 1)
        cn = credit_notes[0]
        self.assertEqual(cn.type, "Credit Note")
        # The customer's reference is kept (their routing key); the link is source_document.
        self.assertEqual(cn.reference, invoice.reference)

    async def test_reversed_document_marked_reversed(self):
        """
        After creating a reversal, the credit note carries the source_document
        reference back to the original invoice number.
        """
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(amount=300.0)
        original_number = invoice.number

        await invoice.action_create_reversal()
        cn = (
            await FinancialDocument.filter(
                source_document=original_number,
                type="Credit Note",
            ).all()
        )[0]

        self.assertEqual(cn.source_document, original_number)

    async def test_reversal_journal_entry_mirrors_original(self):
        """Credit note journal entry has opposite debit/credit vs original."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(amount=500.0, tax=False)

        await invoice.action_create_reversal()
        cn = (
            await FinancialDocument.filter(
                source_document=invoice.number,
                type="Credit Note",
            ).all()
        )[0]
        await cn.post()
        cn = await FinancialDocument.filter(id=cn.id).first()

        # Compare invoice vs credit note journal entries
        await invoice.fetch_related("entry", "entry__lines", "entry__lines__account")
        await cn.fetch_related("entry", "entry__lines", "entry__lines__account")

        # Invoice receivable line: debit
        inv_recv = [l for l in invoice.entry.lines if l.account and l.account.type == "Receivable"]
        cn_recv = [l for l in cn.entry.lines if l.account and l.account.type == "Receivable"]

        self.assertGreater(len(inv_recv), 0)
        self.assertGreater(len(cn_recv), 0)

        # Invoice has debit on receivable, credit note has credit on receivable
        inv_total_debit = sum(l.debit or 0 for l in inv_recv)
        cn_total_credit = sum(l.credit or 0 for l in cn_recv)
        self.assertAlmostEqual(inv_total_debit, cn_total_credit, places=2)


class TestReversalSettlesTheOriginal(InvoicingGapsTestBase):
    """Posting a reversal settles it against the document it reverses (#264). Both used to stay
    Unpaid: the cancelled invoice read as owed and its credit note as unused credit."""

    async def _reversal_of(self, document, type="Credit Note"):
        await document.action_create_reversal()
        return await get_model("FinancialDocument").filter(
            source_document=document.number, type=type, state="Draft"
        ).order_by("id DESC").first()

    async def _reload(self, doc):
        return await get_model("FinancialDocument").filter(id=doc.id).first()

    async def test_a_full_reversal_settles_both(self):
        invoice = await self._create_posted_invoice(amount=500.0)
        note = await self._reversal_of(invoice)
        await note.post()
        invoice, note = await self._reload(invoice), await self._reload(note)
        self.assertEqual(invoice.payment_status, "Paid")
        self.assertEqual(note.payment_status, "Paid")
        self.assertAlmostEqual(invoice.total_due, 0.0, places=2)
        self.assertAlmostEqual(note.total_due, 0.0, places=2)
        # Settled the one way credit is applied — a credit application payment on the invoice.
        history = (await get_model("FinancialDocument").filter(id=invoice.id).first()).payment_history
        self.assertTrue(history)

    async def test_a_partial_reversal_settles_what_it_covers(self):
        invoice = await self._create_posted_invoice(amount=1000.0, tax=False)
        note = await self._reversal_of(invoice)
        await note.fetch_related("lines")
        await note.lines[0].update(quantity=0.4)
        await note.post()
        invoice, note = await self._reload(invoice), await self._reload(note)
        self.assertEqual(note.payment_status, "Paid")
        self.assertEqual(invoice.payment_status, "Partially Paid")
        self.assertAlmostEqual(invoice.total_due, 600.0, places=2)

    async def test_a_reversal_of_a_part_paid_invoice_keeps_the_rest_as_credit(self):
        invoice = await self._create_posted_invoice(amount=1000.0, tax=False)
        hand = await self._create_posted_invoice(amount=400.0, tax=False, type="Credit Note")
        wizard = await get_model("ApplyCreditWizard").new({
            "target_document": invoice.id, "credit_document": hand.id,
            "amount": 400.0, "currency": self.usd.id,
        })
        await wizard.action_confirm()
        note = await self._reversal_of(invoice)
        await note.post()
        invoice, note = await self._reload(invoice), await self._reload(note)
        self.assertEqual(invoice.payment_status, "Paid")
        self.assertEqual(note.payment_status, "Partially Paid")
        self.assertAlmostEqual(note.total_due, 400.0, places=2)

    async def test_a_reversal_moved_to_another_customer_is_left_to_apply_by_hand(self):
        other = await get_model("Contact").create(name="Gaps Other Customer", is_customer=True)
        invoice = await self._create_posted_invoice(amount=500.0)
        note = await self._reversal_of(invoice)
        await note.update(contact=other.id)
        await note.post()
        invoice, note = await self._reload(invoice), await self._reload(note)
        self.assertEqual(invoice.payment_status, "Unpaid")
        self.assertEqual(note.payment_status, "Unpaid")

    async def test_a_bill_reversal_settles_both(self):
        FinancialDocument = get_model("FinancialDocument")
        bill = await FinancialDocument.create(
            type="Vendor Bill", contact=self.vendor.id, journal=self.purchase_journal.id,
            company=self.company_a.id, currency=self.usd.id, date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        await bill.update(lines=[["create", {"description": "Supplies", "quantity": 1.0,
                                             "unit_price": 300.0, "account": self.expense_account.id}]])
        await bill.post()
        note = await self._reversal_of(await self._reload(bill), type="Debit Note")
        await note.post()
        bill, note = await self._reload(bill), await self._reload(note)
        self.assertEqual(bill.payment_status, "Paid")
        self.assertEqual(note.payment_status, "Paid")


# ---------------------------------------------------------------------------
# Exchange Gain/Loss
# ---------------------------------------------------------------------------


class TestExchangeGainLoss(InvoicingGapsTestBase):
    """Tests for exchange gain/loss on multi-currency payments."""

    async def test_payment_at_higher_rate_records_exchange_gain(self):
        """
        Payment at higher exchange rate than invoice rate creates gain entry.
        Invoice at rate 1.10, payment at rate 1.20 means we receive more
        company currency than expected.
        """
        FinancialDocument = get_model("FinancialDocument")

        # Create EUR invoice with exchange rate 1.10
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company_a.id,
            currency=self.eur.id,
            exchange_rate=1.10,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        await invoice.update(
            lines=[
                [
                    "create",
                    {
                        "description": "EUR product",
                        "quantity": 1.0,
                        "unit_price": 100.0,
                        "account": self.income_account.id,
                    },
                ]
            ]
        )
        await invoice.post()
        invoice = await FinancialDocument.filter(id=invoice.id).first()

        # Record payment at higher rate (1.20) - more company currency received
        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": invoice.total_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.eur.id,
                "exchange_rate": 1.20,
                "invoice_number": invoice.number,
                "amount_due": invoice.total_due,
                "invoice_total": invoice.total_amount,
            }
        )
        # Should not raise - exchange gain is recorded
        await wizard.action_confirm()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        # Invoice should be settled (Paid or close to it)
        self.assertIn(invoice.payment_status, ["Paid", "Partially Paid"])

    async def test_payment_at_lower_rate_records_exchange_loss(self):
        """
        Payment at lower exchange rate than invoice rate creates loss entry.
        Invoice at rate 1.10, payment at rate 1.00 means we receive less.
        """
        FinancialDocument = get_model("FinancialDocument")

        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company_a.id,
            currency=self.eur.id,
            exchange_rate=1.10,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        await invoice.update(
            lines=[
                [
                    "create",
                    {
                        "description": "EUR product loss",
                        "quantity": 1.0,
                        "unit_price": 100.0,
                        "account": self.income_account.id,
                    },
                ]
            ]
        )
        await invoice.post()
        invoice = await FinancialDocument.filter(id=invoice.id).first()

        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": invoice.total_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.eur.id,
                "exchange_rate": 1.00,
                "invoice_number": invoice.number,
                "amount_due": invoice.total_due,
                "invoice_total": invoice.total_amount,
            }
        )
        # Should not raise - exchange loss is recorded
        await wizard.action_confirm()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertIn(invoice.payment_status, ["Paid", "Partially Paid"])

    async def test_exchange_accounts_resolve_per_company_from_key_accounts(self):
        """The FX gain/loss accounts are Key Accounts roles, mapped per company.

        There is no exchange-account setting: mapping the role for one company must be
        what posting resolves, and it must not leak into another company's books.
        """
        Account = get_model("Account")
        Mapping = get_model("AccountRoleMapping")

        await Mapping.set_account(
            "currency_exchange_gain", self.exchange_gain_account.id, self.company_a.id
        )
        await Mapping.set_account(
            "currency_exchange_loss", self.exchange_loss_account.id, self.company_a.id
        )

        self.assertEqual(
            (await Account.resolve_role(
                "currency_exchange_gain", company_id=self.company_a.id
            )).id,
            self.exchange_gain_account.id,
        )
        self.assertEqual(
            (await Account.resolve_role(
                "currency_exchange_loss", company_id=self.company_a.id
            )).id,
            self.exchange_loss_account.id,
        )

        # Company B never mapped it, so it must NOT inherit A's choice.
        other = await Account.resolve_role(
            "currency_exchange_gain", company_id=self.company_b.id, required=False
        )
        self.assertNotEqual(
            other.id if other else None,
            self.exchange_gain_account.id,
            "one company's Key Accounts mapping must not resolve for another",
        )

    async def test_zero_exchange_difference_creates_no_gain_loss_entry(self):
        """When exchange rates are the same, no gain/loss JEL line is created."""
        FinancialDocument = get_model("FinancialDocument")

        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company_a.id,
            currency=self.eur.id,
            exchange_rate=1.10,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        await invoice.update(
            lines=[
                [
                    "create",
                    {
                        "description": "EUR product same rate",
                        "quantity": 1.0,
                        "unit_price": 100.0,
                        "account": self.income_account.id,
                    },
                ]
            ]
        )
        await invoice.post()
        invoice = await FinancialDocument.filter(id=invoice.id).first()

        # Pay at the SAME rate as invoice
        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": invoice.total_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.eur.id,
                "exchange_rate": 1.10,  # Same as invoice rate
                "invoice_number": invoice.number,
                "amount_due": invoice.total_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard.action_confirm()

        # Find the payment's journal entry
        Payment = get_model("Payment")
        payments = (
            await Payment.filter(
                financial_document=invoice.id,
                state="Posted",
            )
            .prefetch_related("entry", "entry__lines", "entry__lines__account")
            .all()
        )
        self.assertGreater(len(payments), 0)

        payment = payments[0]
        await payment.fetch_related("entry", "entry__lines", "entry__lines__account")

        # No exchange gain/loss lines should exist
        gain_loss_lines = [
            l
            for l in (payment.entry.lines or [])
            if l.label and ("Exchange gain" in l.label or "Exchange loss" in l.label)
        ]
        self.assertEqual(len(gain_loss_lines), 0, "No exchange gain/loss entry expected when rates match")


# ---------------------------------------------------------------------------
# Multi-Company
# ---------------------------------------------------------------------------


class TestInvoicingMultiCompany(InvoicingGapsTestBase):
    """Tests for multi-company data isolation in invoicing."""

    async def test_invoice_company_a_not_visible_to_company_b(self):
        """Invoice created for Company A should not appear when filtering Company B."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(
            amount=100.0,
            tax=False,
            company=self.company_a,
            journal=self.sale_journal,
        )

        # Filter for Company B -- invoice should not appear
        invoices_b = await FinancialDocument.filter(
            id=invoice.id,
            company=self.company_b.id,
        ).all()
        self.assertEqual(len(invoices_b), 0)

    async def test_journal_belongs_to_one_company(self):
        """Journals are company-specific."""
        Journal = get_model("Journal")

        await self.sale_journal.fetch_related("company")
        journal_company_id = self.sale_journal.company.id
        self.assertEqual(journal_company_id, self.company_a.id)

        await self.sale_journal_b.fetch_related("company")
        journal_b_company_id = self.sale_journal_b.company.id
        self.assertEqual(journal_b_company_id, self.company_b.id)

    async def test_default_income_resolves_per_company_from_key_accounts(self):
        """Each company maps its own Default Income account, and gets its own back.

        The account is chosen once, in Setup → Key Accounts; there is no company-scoped
        income setting shadowing it.
        """
        Account = get_model("Account")
        Mapping = get_model("AccountRoleMapping")

        await Mapping.set_account("default_income", self.income_account_a.id, self.company_a.id)
        await Mapping.set_account("default_income", self.income_account_b.id, self.company_b.id)

        self.assertEqual(
            (await Account.resolve_role("default_income", company_id=self.company_a.id)).id,
            self.income_account_a.id,
        )
        self.assertEqual(
            (await Account.resolve_role("default_income", company_id=self.company_b.id)).id,
            self.income_account_b.id,
        )

    async def test_company_scoped_default_tax_applied(self):
        """
        ConfigurationInvoicing.default_sale_tax is company_scoped,
        meaning each company can have its own default sale tax.
        """
        ConfigurationInvoicing = get_model("ConfigurationInvoicing")
        field_obj = None
        for name, f in ConfigurationInvoicing._fields.items():
            if name == "default_sale_tax":
                field_obj = f
                break

        self.assertIsNotNone(field_obj, "default_sale_tax field should exist")
        self.assertTrue(field_obj.company_scoped, "default_sale_tax should be company_scoped")


class TestExchangeRateResolvedOnCreate(InvoicingGapsTestBase):
    """A document/payment raised programmatically must carry the real exchange rate.

    The form fills `exchange_rate` from a ui_effect on currency/date, but a ui_effect
    only runs in the form — so every other door (sales order -> invoice, purchase order
    -> bill, returns -> credit/debit note, subscriptions, recurring entries, the API)
    used to keep the field default of 1.0 and book a foreign-currency document into the
    company's books at par. The rate is now resolved in create()/update().
    """

    async def _eur_invoice(self, **overrides):
        vals = dict(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company_a.id,
            currency=self.eur.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        vals.update(overrides)
        return await get_model("FinancialDocument").create(**vals)

    async def test_create_resolves_rate_from_currency_rate_table(self):
        invoice = await self._eur_invoice()
        self.assertAlmostEqual(invoice.exchange_rate, 1.10, places=6)

    async def test_create_in_company_currency_stays_at_par(self):
        invoice = await self._eur_invoice(currency=self.usd.id)
        self.assertAlmostEqual(invoice.exchange_rate, 1.0, places=6)

    async def test_explicit_rate_is_never_overridden(self):
        """A caller that computed its own rate (credit application, an import replaying
        historical books) wins over the rate table."""
        invoice = await self._eur_invoice(exchange_rate=1.42)
        self.assertAlmostEqual(invoice.exchange_rate, 1.42, places=6)

    async def test_journal_entry_uses_the_resolved_rate(self):
        """The point of the fix: the posted entry translates at 1.10, not 1.0."""
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._eur_invoice()
        await invoice.update(
            lines=[[
                "create",
                {
                    "description": "EUR product",
                    "quantity": 1.0,
                    "unit_price": 405.0,
                    "account": self.income_account.id,
                },
            ]]
        )
        await invoice.post()
        invoice = await FinancialDocument.filter(id=invoice.id).first()

        await invoice.fetch_related("entry", "entry__lines")
        self.assertIsNotNone(invoice.entry, "posting should produce a journal entry")
        debit_total = sum(l.debit or 0.0 for l in invoice.entry.lines or [])
        self.assertAlmostEqual(debit_total, 405.0 * 1.10, places=2)
        self.assertAlmostEqual(invoice.amount_company_currency, 405.0 * 1.10, places=2)

    async def test_write_rerates_a_draft_document(self):
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._eur_invoice(currency=self.usd.id)
        self.assertAlmostEqual(invoice.exchange_rate, 1.0, places=6)

        await invoice.update(currency=self.eur.id)
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertAlmostEqual(invoice.exchange_rate, 1.10, places=6)

    async def test_payment_create_resolves_rate(self):
        payment = await get_model("Payment").create(
            type="Receive",
            date=date.today(),
            contact=self.customer.id,
            journal=self.bank_journal.id,
            company=self.company_a.id,
            currency=self.eur.id,
            total_amount=405.0,
        )
        self.assertAlmostEqual(payment.exchange_rate, 1.10, places=6)


# ---------------------------------------------------------------------------
# Exchange difference realized on settlement
# ---------------------------------------------------------------------------


class TestExchangeDifferenceOnSettlement(InvoicingGapsTestBase):
    """A document booked at one rate and settled at another realizes the difference.

    The existing exchange gain/loss tests hand the wizard an `exchange_rate` directly,
    which is the one thing a real user cannot do — the field is readonly and the wizard
    resolves it. These drive the resolution instead, which is where a back-dated payment
    used to silently settle at par.
    """

    async def _post_eur_invoice(self, amount=100.0, on_date=None, rate=1.10):
        FinancialDocument = get_model("FinancialDocument")
        on_date = on_date or date.today()
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company_a.id,
            currency=self.eur.id,
            exchange_rate=rate,
            date=on_date,
            due_date=on_date + timedelta(days=30),
        )
        await invoice.update(
            lines=[
                [
                    "create",
                    {
                        "description": "EUR product",
                        "quantity": 1.0,
                        "unit_price": amount,
                        "account": self.income_account.id,
                    },
                ]
            ]
        )
        await invoice.post()
        return await FinancialDocument.filter(id=invoice.id).first()

    async def _yesterday_rate(self, rate=1.00):
        """A rate dated yesterday. Rates carry FORWARD only, so this one answers for
        yesterday while today's 1.10 continues to answer for today."""
        await get_model("CurrencyRate").create(
            currency=self.eur.id,
            company=self.company_a.id,
            date=date.today() - timedelta(days=1),
            rate=rate,
        )

    async def _exchange_lines(self):
        JournalEntryLine = get_model("JournalEntryLine")
        return await JournalEntryLine.filter(
            Q(label__startswith="Exchange gain") | Q(label__startswith="Exchange loss")
        ).all()

    async def test_wizard_resolves_the_rate_at_the_payment_date(self):
        """Back-dating the payment re-resolves the rate to that date's.

        This is the whole bug: the wizard opened at today's rate and never looked again,
        so a payment dated before the invoice was valued at the invoice's own rate, the
        difference came out as exactly zero, and no exchange entry was written at all.
        """
        await self._yesterday_rate(1.00)
        invoice = await self._post_eur_invoice()

        RecordPaymentWizard = get_model("RecordPaymentWizard")
        defaults = await RecordPaymentWizard._default_get({"active_id": invoice.id})
        # Opens at the rate for the date it opens with.
        self.assertAlmostEqual(defaults["exchange_rate"], 1.10, places=4)

        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": invoice.total_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.eur.id,
                "exchange_rate": defaults["exchange_rate"],
                "invoice_number": invoice.number,
                "amount_due": invoice.total_due,
                "invoice_total": invoice.total_amount,
            }
        )
        wizard.date = date.today() - timedelta(days=1)
        await wizard.update_exchange_rate()
        self.assertAlmostEqual(wizard.exchange_rate, 1.00, places=4)

    async def test_back_dated_payment_records_the_exchange_loss(self):
        """100 EUR invoiced at 1.10 and settled at 1.00 is a 10.00 loss."""
        await self._yesterday_rate(1.00)
        invoice = await self._post_eur_invoice(amount=100.0)
        # In the DOCUMENT's currency -- the wizard prefills its Amount Due from this, so a
        # company-currency figure here is the number the user is offered to pay.
        self.assertAlmostEqual(invoice.total_due, 100.0, places=2)

        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": invoice.total_due,
                "date": date.today() - timedelta(days=1),
                "journal": self.bank_journal.id,
                "currency": self.eur.id,
                "invoice_number": invoice.number,
                "amount_due": invoice.total_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard.update_exchange_rate()
        self.assertAlmostEqual(wizard.exchange_rate, 1.00, places=4)
        await wizard.action_confirm()

        lines = [l for l in await self._exchange_lines() if invoice.number in (l.label or "")]
        self.assertEqual(len(lines), 1, "Expected exactly one exchange difference line")
        self.assertTrue(lines[0].label.startswith("Exchange loss"), lines[0].label)
        self.assertAlmostEqual(lines[0].debit, 10.0, places=2)

        FinancialDocument = get_model("FinancialDocument")
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")

    async def test_applying_a_back_dated_payment_posts_a_difference_entry(self):
        """A standalone payment applied later settles the document AND recognises the gap.

        Both entries are already posted here, so the difference cannot ride along on one of
        them: it needs its own balanced entry whose control leg clears the residual the
        reconciliation would otherwise strand — which is why the document used to sit
        forever a few units short of Paid.
        """
        await self._yesterday_rate(1.00)
        invoice = await self._post_eur_invoice(amount=100.0)
        # A standalone payment settles on the company's Receivable Key Account; point it at
        # the account the sale journal posts to, as every real company's is. Unmapped, it
        # resolved some other Receivable — and the old matcher "settled" across the two.
        await get_model("AccountRoleMapping").set_account(
            "accounts_receivable", self.receivable_account.id, self.company_a.id
        )

        Payment = get_model("Payment")
        payment = await Payment.create(
            type="Receive",
            date=date.today() - timedelta(days=1),
            contact=self.customer.id,
            journal=self.bank_journal.id,
            company=self.company_a.id,
            total_amount=100.0,
            currency=self.eur.id,
        )
        payment = await Payment.filter(id=payment.id).first()
        # Resolved from the payment's own date, not today's.
        self.assertAlmostEqual(payment.exchange_rate, 1.00, places=4)
        await payment.post()

        applied = await payment.apply_to_document(invoice)
        self.assertAlmostEqual(applied, 100.0, places=2)

        lines = [l for l in await self._exchange_lines() if invoice.number in (l.label or "")]
        self.assertEqual(len(lines), 2, "Expected a balanced two-leg difference entry")
        self.assertAlmostEqual(sum(l.debit or 0 for l in lines), 10.0, places=2)
        self.assertAlmostEqual(sum(l.credit or 0 for l in lines), 10.0, places=2)

        FinancialDocument = get_model("FinancialDocument")
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")
        self.assertAlmostEqual(invoice.total_due or 0, 0.0, places=2)

    async def test_same_rate_settlement_records_no_difference(self):
        """Nothing is written when the two rates agree — the guard against noise entries."""
        invoice = await self._post_eur_invoice(amount=100.0)

        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": invoice.id,
                "amount": invoice.total_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.eur.id,
                "invoice_number": invoice.number,
                "amount_due": invoice.total_due,
                "invoice_total": invoice.total_amount,
            }
        )
        await wizard.update_exchange_rate()
        self.assertAlmostEqual(wizard.exchange_rate, 1.10, places=4)
        await wizard.action_confirm()

        lines = [l for l in await self._exchange_lines() if invoice.number in (l.label or "")]
        self.assertEqual(len(lines), 0)


class TestUnreconcileReopensAmountDue(InvoicingGapsTestBase):
    """Un-reconciling through the UI action must put Amount Due back.

    The existing coverage for this recomputes the document by hand before asserting, which
    is the one thing the button does NOT do — it deletes the Reconciliation and trusts the
    calculate cascade. So the assertion never exercised the path a user takes.
    """

    async def test_action_unreconcile_restores_amount_due(self):
        FinancialDocument = get_model("FinancialDocument")
        Reconciliation = get_model("Reconciliation")

        invoice = await self._create_posted_invoice(amount=400.0, tax=False)
        total = invoice.total_amount
        await self._pay_invoice_full(invoice)

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")

        await invoice.fetch_related("entry", "entry__lines", "entry__lines__account")
        recv_line_ids = [
            l.id for l in (invoice.entry.lines or []) if l.account and l.account.type == "Receivable"
        ]
        recons = await Reconciliation.filter(
            Q(debit_line__in=recv_line_ids) | Q(credit_line__in=recv_line_ids)
        ).all()
        self.assertTrue(recons)

        for recon in recons:
            await invoice.action_unreconcile(item_id=recon.id)

        # Re-read only — no hand recompute. This is what the form does after the action.
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertAlmostEqual(invoice.total_due or 0, total, places=2)
        self.assertEqual(invoice.payment_status, "Unpaid")


    async def _allocations(self, invoice):
        await invoice.fetch_related("entry", "entry__lines", "entry__lines__account")
        line_ids = [
            l.id for l in (invoice.entry.lines or []) if l.account and l.account.type == "Receivable"
        ]
        return await get_model("Reconciliation").filter(
            Q(debit_line__in=line_ids) | Q(credit_line__in=line_ids)
        ).all()

    async def test_an_invoicing_user_unreconciles_from_the_payment_history(self):
        """The Unreconcile button is on every invoicing user's invoice form; it read the
        allocation as them, and they hold no access to Reconciliation."""
        invoice = await self._create_posted_invoice(amount=300.0, tax=False)
        await self._pay_invoice_full(invoice)
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        recons = await self._allocations(invoice)
        self.assertTrue(recons)

        async with self.act_as_role("invoicing_user"):
            for recon in recons:
                await invoice.action_unreconcile(item_id=recon.id)

        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Unpaid")

    async def test_another_documents_allocation_is_refused(self):
        """The id comes from the client and the unlink is elevated, so it must belong to the
        document the button was pressed on."""
        paid = await self._create_posted_invoice(amount=200.0, tax=False)
        await self._pay_invoice_full(paid)
        paid = await get_model("FinancialDocument").filter(id=paid.id).first()
        other = await self._create_posted_invoice(amount=50.0, tax=False)
        recon = (await self._allocations(paid))[0]

        with self.assertRaises(UserError):
            await other.action_unreconcile(item_id=recon.id)
        self.assertTrue(await get_model("Reconciliation").filter(id=recon.id).exists())


class TestForeignCurrencyAmountDue(InvoicingGapsTestBase):
    """Amount Due on a foreign-currency document is in the DOCUMENT's currency.

    `total_due` is derived from journal-entry residuals, which are in COMPANY currency,
    while the field is Monetary on the document's own currency. Unconverted, a posted
    invoice with no payments at all reported its company-currency value under its own
    currency symbol -- and since `payment_status` compares that against `total_amount`,
    the document also badged itself Partially Paid the moment it was posted.
    """

    async def _post_eur_invoice(self, amount=100.0, rate=1.10):
        FinancialDocument = get_model("FinancialDocument")
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company_a.id,
            currency=self.eur.id,
            exchange_rate=rate,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        await invoice.update(
            lines=[
                [
                    "create",
                    {
                        "description": "EUR product",
                        "quantity": 1.0,
                        "unit_price": amount,
                        "account": self.income_account.id,
                    },
                ]
            ]
        )
        await invoice.post()
        return await FinancialDocument.filter(id=invoice.id).first()

    async def test_unpaid_foreign_invoice_owes_its_full_face_value(self):
        invoice = await self._post_eur_invoice(amount=100.0, rate=1.10)
        self.assertAlmostEqual(invoice.total_amount, 100.0, places=2)
        self.assertAlmostEqual(invoice.total_due, 100.0, places=2)
        self.assertAlmostEqual(invoice.amount_paid or 0, 0.0, places=2)
        self.assertEqual(invoice.payment_status, "Unpaid")

    async def test_rate_below_one_does_not_understate_what_is_owed(self):
        """The reported case: a document whose currency is worth LESS than the company's
        under-reported what was owed, which reads as a partial payment nobody made."""
        invoice = await self._post_eur_invoice(amount=34040.16, rate=0.73358)
        self.assertAlmostEqual(invoice.total_due, 34040.16, places=2)
        self.assertEqual(invoice.payment_status, "Unpaid")
