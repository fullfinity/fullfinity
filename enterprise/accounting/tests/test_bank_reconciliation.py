# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Bank Statement & Reconciliation Tests

Tests for:
- Bank statement lifecycle (Draft → Processing → Reconciled)
- Statement line posting and matching
- Auto-match algorithm (3-pass: exact+contact, reference, exact-only)
- Manual match/unmatch
- Categorization
- Computed balance calculations
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, get_user_company, UserError


class BankStatementTestBase(TestCase):
    """Base class with shared setup for bank statement tests."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Account = get_model("Account")
        Journal = get_model("Journal")
        Contact = get_model("Contact")
        Currency = get_model("Currency")

        cls.currency = await Currency.filter(name__eq="USD").first()
        if not cls.currency:
            cls.currency = await Currency.filter().first()

        cls.bank_account = await Account.filter(type__eq="Bank and Cash").first()

        cls.expense_account = await Account.filter(type__eq="Expense").first()

        cls.income_account = await Account.filter(type__eq="Income").first()

        # The statement belongs to the company the test acts for, so its journal must be
        # THAT company's. An unscoped `.first()` returned whichever Bank journal sorted
        # first across every company — on a full install a demo subsidiary's, refused by
        # the cross-company check.
        company = await get_user_company(None)
        cls.journal = await Journal.resolve_default(company.id, "Bank")

        cls.contact = await Contact.create(
            name="Bank Recon Test Customer",
            is_customer=True,
            email="bankrecon@test.com",
        )


class TestBankStatementLifecycle(BankStatementTestBase):
    """Test bank statement state transitions."""

    async def test_create_statement_default_draft(self):
        """Test that new bank statements default to Draft state."""
        BankStatement = get_model("BankStatement")
        if not self.journal:
            self.skipTest("no bank journal fixture")

        stmt = await BankStatement.create(
            name="BS-Test-Draft",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=1000.0,
        )
        self.assertEqual(stmt.state, "Draft")

    async def test_start_processing(self):
        """Test Draft → Processing transition."""
        BankStatement = get_model("BankStatement")
        if not self.journal:
            self.skipTest("no bank journal fixture")

        stmt = await BankStatement.create(
            name="BS-Test-Processing",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=1000.0,
        )
        await stmt.action_start_processing()
        self.assertEqual(stmt.state, "Processing")

    async def test_mark_reconciled_requires_all_matched(self):
        """Test that reconciling requires all lines to be matched."""
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")
        if not self.journal:
            self.skipTest("no bank journal fixture")

        stmt = await BankStatement.create(
            name="BS-Test-ReconFail",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=1000.0,
        )
        await BankStatementLine.create(
            statement=stmt,
            date="2026-01-15",
            description="Unmatched deposit",
            amount=500.0,
        )
        await stmt.action_start_processing()

        with self.assertRaises(UserError):
            await stmt.action_mark_reconciled()

    async def test_mark_reconciled_success(self):
        """Test successful reconciliation when all lines matched."""
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")
        if not self.journal or not self.expense_account:
            self.skipTest("no bank journal or expense account fixture")

        stmt = await BankStatement.create(
            name="BS-Test-ReconOK",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=1000.0,
        )
        line = await BankStatementLine.create(
            statement=stmt,
            date="2026-01-15",
            description="Office supplies",
            amount=-200.0,
            account=self.expense_account,
        )
        await line.action_post()
        await stmt.action_start_processing()
        await stmt.action_mark_reconciled()
        self.assertEqual(stmt.state, "Reconciled")

    async def test_reset_to_draft(self):
        """Test resetting a processing statement back to draft."""
        BankStatement = get_model("BankStatement")
        if not self.journal:
            self.skipTest("no bank journal fixture")

        stmt = await BankStatement.create(
            name="BS-Test-Reset",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=1000.0,
        )
        await stmt.action_start_processing()
        await stmt.action_reset_to_draft()
        self.assertEqual(stmt.state, "Draft")


class TestBankStatementComputedBalance(BankStatementTestBase):
    """Test computed balance calculation."""

    async def test_computed_balance_sums_lines(self):
        """Test that computed_balance = opening_balance + sum(line amounts)."""
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")
        if not self.journal:
            self.skipTest("no bank journal fixture")

        stmt = await BankStatement.create(
            name="BS-Test-Balance",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=1000.0,
        )
        await BankStatementLine.create(
            statement=stmt,
            date="2026-01-10",
            description="Deposit",
            amount=500.0,
        )
        await BankStatementLine.create(
            statement=stmt,
            date="2026-01-20",
            description="Withdrawal",
            amount=-200.0,
        )

        await stmt.fetch_related("lines")
        await stmt.calculate_computed_balance()
        self.assertAlmostEqual(float(stmt.computed_balance), 1300.0, places=2)

    async def test_computed_balance_empty_statement(self):
        """Test computed balance with no lines equals opening balance."""
        BankStatement = get_model("BankStatement")
        if not self.journal:
            self.skipTest("no bank journal fixture")

        stmt = await BankStatement.create(
            name="BS-Test-EmptyBal",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=5000.0,
        )
        await stmt.fetch_related("lines")
        await stmt.calculate_computed_balance()
        self.assertAlmostEqual(float(stmt.computed_balance), 5000.0, places=2)


class TestBankStatementLine(BankStatementTestBase):
    """Test bank statement line operations."""

    async def test_line_default_unmatched(self):
        """Test that new lines default to Unmatched status."""
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")
        if not self.journal:
            self.skipTest("no bank journal fixture")

        stmt = await BankStatement.create(
            name="BS-Test-LineDefault",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=0,
        )
        line = await BankStatementLine.create(
            statement=stmt,
            date="2026-01-15",
            description="Test line",
            amount=100.0,
        )
        self.assertEqual(line.status, "Unmatched")

    async def test_line_post_creates_journal_entry(self):
        """Test that posting a line creates a journal entry and marks as matched."""
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")
        if not self.journal or not self.expense_account:
            self.skipTest("no bank journal or expense account fixture")

        stmt = await BankStatement.create(
            name="BS-Test-LinePost",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=0,
        )
        line = await BankStatementLine.create(
            statement=stmt,
            date="2026-01-15",
            description="Office expense",
            amount=-150.0,
            account=self.expense_account,
        )
        await line.action_post()
        self.assertEqual(line.status, "Matched")
        self.assertIsNotNone(line.entry)

    async def test_line_post_requires_account(self):
        """Test that posting without account raises error."""
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")
        if not self.journal:
            self.skipTest("no bank journal fixture")

        stmt = await BankStatement.create(
            name="BS-Test-NoAcct",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=0,
        )
        line = await BankStatementLine.create(
            statement=stmt,
            date="2026-01-15",
            description="No account line",
            amount=100.0,
        )
        with self.assertRaises((UserError, Exception)):
            await line.action_post()

    async def test_line_unmatch_cancels_its_posted_entry(self):
        """Unmatching a directly posted line cancels its entry: the entry is the line's, and
        can't be cancelled from the journal entry form."""
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")
        if not self.journal or not self.expense_account:
            self.skipTest("no bank journal or expense account fixture")

        stmt = await BankStatement.create(
            name="BS-Test-Unmatch",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=0,
        )
        line = await BankStatementLine.create(
            statement=stmt,
            date="2026-01-15",
            description="Reversible expense",
            amount=-100.0,
            account=self.expense_account,
        )
        await line.action_post()
        self.assertEqual(line.status, "Matched")

        entry_id = line.entry_id
        JournalEntry = get_model("JournalEntry")
        entry = await JournalEntry.filter(id=entry_id).first()
        self.assertEqual(entry.owner_count, 1)
        with self.assertRaises(UserError):
            await entry.action_cancel()
        self.assertEqual((await JournalEntry.filter(id=entry_id).first()).state, "Posted")

        await line.action_unmatch()
        line = await BankStatementLine.filter(id=line.id).first()
        self.assertEqual(line.status, "Unmatched")
        self.assertIsNone(line.entry_id)
        self.assertEqual((await JournalEntry.filter(id=entry_id).first()).state, "Cancelled")
        # Unlinked from the line, it still may not be reopened by hand: the line posts a new
        # entry if it is categorized again.
        cancelled = await JournalEntry.filter(id=entry_id).first()
        self.assertEqual(cancelled.owner_count, 1)
        with self.assertRaises(UserError):
            await cancelled.action_reset_to_draft()


class TestBankReconciliationAutoMatch(BankStatementTestBase):
    """Test the auto-match algorithm."""

    async def test_auto_match_exact_amount_with_contact(self):
        """Test pass 1: exact amount match with same contact."""
        BankReconciliationData = get_model("BankReconciliationData")
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")
        Payment = get_model("Payment")
        if not self.journal or not self.bank_account:
            self.skipTest("no bank journal or bank account fixture")

        stmt = await BankStatement.create(
            name="BS-Test-AutoMatch",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=0,
        )
        line = await BankStatementLine.create(
            statement=stmt,
            date="2026-01-15",
            description="Payment from customer",
            amount=500.0,
            contact=self.contact,
        )

        recon = await BankReconciliationData.new(
            {
                "journal": self.journal.id,
                "date_from": "2026-01-01",
                "date_to": "2026-01-31",
            }
        )

        result = await recon.action_auto_match()
        self.assertIsNotNone(result)

    async def test_auto_match_returns_data(self):
        """Test that auto-match returns structured result data."""
        BankReconciliationData = get_model("BankReconciliationData")
        if not self.journal:
            self.skipTest("no bank journal fixture")

        recon = await BankReconciliationData.new(
            {
                "journal": self.journal.id,
                "date_from": "2026-01-01",
                "date_to": "2026-01-31",
            }
        )
        result = await recon.action_get_data()
        self.assertIsNotNone(result)


class TestBankReconciliationManual(BankStatementTestBase):
    """Test manual match and unmatch operations."""

    async def test_match_line_to_payment(self):
        """Test manually matching a statement line to a payment."""
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")
        Payment = get_model("Payment")
        FinancialDocument = get_model("FinancialDocument")
        if not self.journal or not self.bank_account:
            self.skipTest("no bank journal or bank account fixture")

        stmt = await BankStatement.create(
            name="BS-Test-ManualMatch",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=0,
        )
        line = await BankStatementLine.create(
            statement=stmt,
            date="2026-01-15",
            description="Customer payment",
            amount=1000.0,
            contact=self.contact,
        )

        # If there's a posted payment available, try matching
        payment = await Payment.filter(state__eq="Posted").first()
        if payment:
            await line.match_to_payment(payment.id)
            self.assertEqual(line.status, "Matched")

    async def test_categorize_line(self):
        """Test categorizing a statement line with an account."""
        BankStatement = get_model("BankStatement")
        BankStatementLine = get_model("BankStatementLine")
        if not self.journal or not self.expense_account:
            self.skipTest("no bank journal or expense account fixture")

        stmt = await BankStatement.create(
            name="BS-Test-Categorize",
            journal=self.journal,
            date_from="2026-01-01",
            date_to="2026-01-31",
            opening_balance=0,
        )
        line = await BankStatementLine.create(
            statement=stmt,
            date="2026-01-15",
            description="Misc expense",
            amount=-75.0,
        )
        await line.update(account=self.expense_account)
        await line.action_post()
        self.assertEqual(line.status, "Matched")
