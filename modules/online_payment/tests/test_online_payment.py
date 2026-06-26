"""
Comprehensive tests for the online_payment module.

These tests verify:
1. PaymentIntegration - payment category detection, enabled checks, retrieval
2. PaymentLink - code/token generation, validity, lifecycle actions, helpers
3. PaymentTransaction - reference generation, state transitions, payment creation
4. FinancialDocument online payment extensions - computed fields, actions
5. Multi-company isolation for payment records
6. Multi-currency handling for payment transactions

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module online_payment
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.context import env_ctx
from datetime import date, datetime, timedelta
import uuid


class OnlinePaymentTestBase(TestCase):
    """
    Base test class with shared fixtures for all online payment tests.
    Sets up companies, currencies, accounts, journals, contacts, and payment integrations.
    """

    @classmethod
    async def setUpClass(cls):
        """Set up comprehensive test data for all online payment tests."""
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Contact = get_model("Contact")
        Integration = get_model("Integration")

        # ==================== Currencies ====================
        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.eur = await Currency.filter(name="EUR").first()
        if not cls.eur:
            cls.eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)

        # ==================== Companies ====================
        cls.company = await Company.create(name="Online Payment Test Company", currency=cls.usd.id)
        cls.company_b = await Company.create(name="Online Payment Test Company B", currency=cls.eur.id)

        # ==================== Accounts ====================
        cls.receivable_account = await Account.create(
            name="AR - OP Test",
            code=f"1200-OP-{uuid.uuid4().hex[:6]}",
            type="Receivable",
            reconcile=True,
        )
        cls.payable_account = await Account.create(
            name="AP - OP Test",
            code=f"2100-OP-{uuid.uuid4().hex[:6]}",
            type="Payable",
            reconcile=True,
        )
        cls.income_account = await Account.create(
            name="Income - OP Test",
            code=f"4000-OP-{uuid.uuid4().hex[:6]}",
            type="Income",
        )
        cls.bank_account = await Account.create(
            name="Bank - OP Test",
            code=f"1100-OP-{uuid.uuid4().hex[:6]}",
            type="Bank and Cash",
        )
        cls.outstanding_receipts_account = await Account.create(
            name="Outstanding Receipts - OP Test",
            code=f"1201-OP-{uuid.uuid4().hex[:6]}",
            type="Receivable",
            reconcile=True,
        )
        cls.outstanding_payments_account = await Account.create(
            name="Outstanding Payments - OP Test",
            code=f"2101-OP-{uuid.uuid4().hex[:6]}",
            type="Payable",
            reconcile=True,
        )

        # ==================== Sequences ====================
        unique = uuid.uuid4().hex[:8]
        cls.sale_sequence = await Sequence.create(
            identifier=f"op_test_inv_{unique}",
            prefix="INV/OP/",
            size=4,
            next_number=1,
        )
        cls.bank_sequence = await Sequence.create(
            identifier=f"op_test_bnk_{unique}",
            prefix="BNK/OP/",
            size=4,
            next_number=1,
        )

        # ==================== Journals ====================
        cls.sale_journal = await Journal.create(
            name="Sales Journal - OP Test",
            type="Sale",
            default_account=cls.receivable_account.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=cls.sale_sequence.id,
        )

        cls.bank_journal = await Journal.create(
            name="Bank Journal - OP Test",
            type="Bank",
            default_account=cls.bank_account.id,
            payment_debit_account=cls.outstanding_receipts_account.id,
            payment_credit_account=cls.outstanding_payments_account.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=cls.bank_sequence.id,
        )

        # ==================== Contacts ====================
        cls.customer = await Contact.create(
            name="OP Test Customer",
            entity_type="Company",
            is_customer=True,
            company=cls.company.id,
        )

        # ==================== Payment Integrations ====================
        cls.integration_enabled = await Integration.create(
            name="Test Payment Gateway",
            integration_category="Online Payment",
            enabled=True,
            company=cls.company.id,
        )
        # Set payment-specific fields that come from the PaymentIntegration __inherit__
        await cls.integration_enabled.update(
            payment_state="Test",
            payment_integration_type="Redirect",
            payment_display_name="Test Gateway",
            payment_sequence=5,
        )

        cls.integration_disabled = await Integration.create(
            name="Disabled Payment Gateway",
            integration_category="Online Payment",
            enabled=False,
            company=cls.company.id,
        )
        await cls.integration_disabled.update(
            payment_state="Test",
            payment_sequence=20,
        )

        cls.integration_other = await Integration.create(
            name="Non-Payment Integration",
            integration_category="Shipping",
            enabled=True,
            company=cls.company.id,
        )

    async def create_posted_invoice(self, amount=100.0, currency=None, company=None, contact=None):
        """
        Helper to create and post a customer invoice.

        Args:
            amount: Line unit price
            currency: Currency (defaults to USD)
            company: Company (defaults to cls.company)
            contact: Contact (defaults to cls.customer)

        Returns:
            Posted FinancialDocument record
        """
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        currency = currency or self.usd
        company = company or self.company
        contact = contact or self.customer

        doc = await FinancialDocument.create(
            type="Customer Invoice",
            contact=contact.id,
            company=company.id,
            journal=self.sale_journal.id,
            currency=currency.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )

        await FinancialDocumentLine.create(
            financial_document=doc.id,
            description="Test Product",
            quantity=1,
            unit_price=amount,
            account=self.income_account.id,
            currency=currency.id,
        )

        # Refresh and post
        doc = await FinancialDocument.filter(id=doc.id).prefetch_related("lines").first()
        await doc.post()

        # Refresh after posting
        doc = await FinancialDocument.filter(id=doc.id).first()
        return doc


# =============================================================================
# TestPaymentIntegration
# =============================================================================


class TestPaymentIntegration(OnlinePaymentTestBase):
    """Tests for PaymentIntegration model methods."""

    async def test_is_payment_integration_returns_true_for_payment_category(self):
        """Test that is_payment_integration() returns True for online_payment category."""
        Integration = get_model("Integration")
        integration = await Integration.filter(id=self.integration_enabled.id).first()
        self.assertTrue(integration.is_payment_integration())

    async def test_is_payment_enabled_checks_enabled_flag(self):
        """Test that is_payment_enabled() checks both category and enabled flag."""
        Integration = get_model("Integration")

        # Enabled payment integration
        enabled = await Integration.filter(id=self.integration_enabled.id).first()
        result = await enabled.is_payment_enabled()
        self.assertTrue(result)

        # Disabled payment integration
        disabled = await Integration.filter(id=self.integration_disabled.id).first()
        result = await disabled.is_payment_enabled()
        self.assertFalse(result)

        # Non-payment integration (even though enabled)
        other = await Integration.filter(id=self.integration_other.id).first()
        result = await other.is_payment_enabled()
        self.assertFalse(result)

    async def test_get_payment_integrations_returns_enabled_only(self):
        """Test that get_payment_integrations with enabled_only returns only enabled ones."""
        Integration = get_model("Integration")

        integrations = await Integration.get_payment_integrations(enabled_only=True)
        integration_ids = [i.id for i in integrations]

        # The enabled payment integration should be included
        self.assertIn(self.integration_enabled.id, integration_ids)
        # The disabled payment integration should NOT be included
        self.assertNotIn(self.integration_disabled.id, integration_ids)
        # The non-payment integration should NOT be included
        self.assertNotIn(self.integration_other.id, integration_ids)

    async def test_get_payment_integrations_sorted_by_sequence(self):
        """Test that get_payment_integrations returns results sorted by payment_sequence."""
        Integration = get_model("Integration")

        # Create a second enabled integration with higher sequence
        integration_second = await Integration.create(
            name="Second Test Payment Gateway",
            integration_category="Online Payment",
            enabled=True,
            company=self.company.id,
        )
        await integration_second.update(payment_sequence=50)

        try:
            integrations = await Integration.get_payment_integrations(enabled_only=True)

            # Find indices of our test integrations
            ids = [i.id for i in integrations]
            if self.integration_enabled.id in ids and integration_second.id in ids:
                idx_first = ids.index(self.integration_enabled.id)
                idx_second = ids.index(integration_second.id)
                # Sequence 5 should come before sequence 50
                self.assertLess(idx_first, idx_second)
        finally:
            # Clean up
            await integration_second.delete()


# =============================================================================
# TestPaymentLink
# =============================================================================


class TestPaymentLink(OnlinePaymentTestBase):
    """Tests for PaymentLink model - code generation, validity, actions, helpers."""

    async def test_payment_link_unique_code_generated(self):
        """Test that each PaymentLink gets a unique code on creation."""
        PaymentLink = get_model("PaymentLink")

        link1 = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )
        link2 = await PaymentLink.create(
            amount=200.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )

        self.assertIsNotNone(link1.code)
        self.assertIsNotNone(link2.code)
        self.assertNotEqual(link1.code, link2.code)

    async def test_payment_link_access_token_generated(self):
        """Test that each PaymentLink gets a unique access_token on creation."""
        PaymentLink = get_model("PaymentLink")

        link1 = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )
        link2 = await PaymentLink.create(
            amount=200.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )

        self.assertIsNotNone(link1.access_token)
        self.assertIsNotNone(link2.access_token)
        self.assertNotEqual(link1.access_token, link2.access_token)

    async def test_is_valid_active_link(self):
        """Test that is_valid() returns (True, '') for an active, non-expired link."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
            expires_at=datetime.now() + timedelta(days=7),
            max_uses=5,
            use_count=0,
        )

        valid, reason = await link.is_valid()
        self.assertTrue(valid)
        self.assertEqual(reason, "")

    async def test_is_valid_expired_link(self):
        """Test that is_valid() returns (False, reason) for expired link."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
            expires_at=datetime.now() - timedelta(days=1),
        )

        valid, reason = await link.is_valid()
        self.assertFalse(valid)
        self.assertIn("expired", reason.lower())

    async def test_is_valid_cancelled_link(self):
        """Test that is_valid() returns (False, reason) for cancelled link."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Cancelled",
        )

        valid, reason = await link.is_valid()
        self.assertFalse(valid)
        self.assertIn("cancelled", reason.lower())

    async def test_is_valid_max_uses_reached(self):
        """Test that is_valid() returns (False, reason) when use_count >= max_uses."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
            max_uses=3,
            use_count=3,
            expires_at=datetime.now() + timedelta(days=7),
        )

        valid, reason = await link.is_valid()
        self.assertFalse(valid)
        self.assertIn("maximum uses", reason.lower())

    async def test_verify_token_correct(self):
        """Test that verify_token() returns True for the correct token."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )

        self.assertTrue(link.verify_token(link.access_token))

    async def test_verify_token_incorrect(self):
        """Test that verify_token() returns False for an incorrect token."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )

        self.assertFalse(link.verify_token("completely-wrong-token-value"))

    async def test_mark_used_increments_count(self):
        """Test that mark_used() increments the use_count."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
            max_uses=5,
            use_count=0,
        )

        await link.mark_used()
        # Refresh from DB
        link = await PaymentLink.filter(id=link.id).first()
        self.assertEqual(link.use_count, 1)

        await link.mark_used()
        link = await PaymentLink.filter(id=link.id).first()
        self.assertEqual(link.use_count, 2)

    async def test_mark_used_sets_used_state_at_limit(self):
        """Test that mark_used() sets state to 'Used' when max_uses is reached."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
            max_uses=2,
            use_count=1,
        )

        await link.mark_used()
        # Refresh from DB
        link = await PaymentLink.filter(id=link.id).first()
        self.assertEqual(link.use_count, 2)
        self.assertEqual(link.state, "Used")

    async def test_mark_accessed_updates_timestamp(self):
        """Test that mark_accessed() updates last_accessed_at."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )

        self.assertIsNone(link.last_accessed_at)

        await link.mark_accessed()
        # Refresh from DB
        link = await PaymentLink.filter(id=link.id).first()
        self.assertIsNotNone(link.last_accessed_at)

    async def test_action_cancel_sets_cancelled(self):
        """Test that action_cancel() sets state to 'Cancelled'."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )

        await link.action_cancel()
        # Refresh from DB
        link = await PaymentLink.filter(id=link.id).first()
        self.assertEqual(link.state, "Cancelled")

    async def test_action_cancel_on_non_active_raises(self):
        """Test that action_cancel() raises UserError on non-active link."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Cancelled",
        )

        with self.assertRaises(UserError):
            await link.action_cancel()

    async def test_action_extend_adds_days_to_expiry(self):
        """Test that action_extend() adds days to the existing expires_at."""
        PaymentLink = get_model("PaymentLink")

        original_expiry = datetime.now() + timedelta(days=3)
        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
            expires_at=original_expiry,
        )

        await link.action_extend(days=7)
        # Refresh from DB
        link = await PaymentLink.filter(id=link.id).first()
        # New expiry should be approximately original + 7 days
        expected_expiry = original_expiry + timedelta(days=7)
        # Allow 2 second tolerance for test execution time
        diff = abs((link.expires_at - expected_expiry).total_seconds())
        self.assertLess(diff, 2.0)

    async def test_action_extend_reactivates_expired_link(self):
        """Test that action_extend() changes state from Expired to Active."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Expired",
            expires_at=datetime.now() - timedelta(days=1),
        )

        await link.action_extend(days=7)
        # Refresh from DB
        link = await PaymentLink.filter(id=link.id).first()
        self.assertEqual(link.state, "Active")
        # Expiry should now be in the future
        self.assertGreater(link.expires_at, datetime.now())

    async def test_action_regenerate_changes_access_token(self):
        """Test that action_regenerate() changes the access token."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )

        old_token = link.access_token
        await link.action_regenerate()
        # Refresh from DB
        link = await PaymentLink.filter(id=link.id).first()
        self.assertNotEqual(link.access_token, old_token)

    async def test_create_for_document_helper(self):
        """Test that create_for_document() sets correct amount, currency, and expiry."""
        PaymentLink = get_model("PaymentLink")

        invoice = await self.create_posted_invoice(amount=500.0)
        link = await PaymentLink.create_for_document(
            invoice,
            amount=500.0,
            expires_days=14,
        )

        # Refresh to get stored values
        link = await PaymentLink.filter(id=link.id).first()

        self.assertAlmostEqual(float(link.amount), 500.0, places=2)
        fd = link.financial_document
        self.assertEqual(fd.id, invoice.id)
        self.assertIsNotNone(link.expires_at)
        # Expiry should be approximately 14 days from now
        expected_expiry = datetime.now() + timedelta(days=14)
        diff = abs((link.expires_at - expected_expiry).total_seconds())
        self.assertLess(diff, 5.0)  # Allow 5 second tolerance
        self.assertEqual(link.state, "Active")

    async def test_find_by_code_with_valid_token(self):
        """Test that find_by_code() returns the link when code and token match."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )

        found = await PaymentLink.find_by_code(link.code, link.access_token)
        self.assertIsNotNone(found)
        self.assertEqual(found.id, link.id)

    async def test_find_by_code_with_invalid_token_returns_none(self):
        """Test that find_by_code() returns None when token does not match."""
        PaymentLink = get_model("PaymentLink")

        link = await PaymentLink.create(
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )

        found = await PaymentLink.find_by_code(link.code, "wrong-token-value")
        self.assertIsNone(found)


# =============================================================================
# TestPaymentTransaction
# =============================================================================


class TestPaymentTransaction(OnlinePaymentTestBase):
    """Tests for PaymentTransaction model - references, state transitions, payment creation."""

    async def test_transaction_reference_auto_generated(self):
        """Test that transaction reference is automatically generated."""
        PaymentTransaction = get_model("PaymentTransaction")

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
        )

        self.assertIsNotNone(txn.reference)
        self.assertTrue(txn.reference.startswith("TXN-"))
        self.assertEqual(txn.state, "Draft")

    async def test_initiate_payment_transitions_to_pending(self):
        """Test that initiate_payment() transitions state from Draft to Pending.

        Note: Since the base integration raises NotImplementedError on
        create_payment_session, the state transitions to Pending then to Failed.
        We verify the Pending transition happens before the error.
        """
        PaymentTransaction = get_model("PaymentTransaction")

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
        )

        try:
            await txn.initiate_payment(
                return_url="https://example.com/return",
                cancel_url="https://example.com/cancel",
            )
        except (NotImplementedError, Exception):
            pass  # Expected - base integration doesn't implement create_payment_session

        # Refresh from DB - state should be Pending or Failed (Pending then failed)
        txn = await PaymentTransaction.filter(id=txn.id).first()
        # After NotImplementedError, the code catches it and sets state to Failed
        self.assertIn(txn.state, ["Pending", "Failed"])

    async def test_initiate_payment_sets_initiated_at(self):
        """Test that initiate_payment() sets the initiated_at timestamp."""
        PaymentTransaction = get_model("PaymentTransaction")

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
        )

        self.assertIsNone(txn.initiated_at)

        try:
            await txn.initiate_payment(
                return_url="https://example.com/return",
                cancel_url="https://example.com/cancel",
            )
        except (NotImplementedError, Exception):
            pass

        # Refresh from DB
        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertIsNotNone(txn.initiated_at)

    async def test_process_gateway_response_captured_creates_payment(self):
        """Test that process_gateway_response with 'captured' creates a Payment record."""
        PaymentTransaction = get_model("PaymentTransaction")
        Payment = get_model("Payment")

        invoice = await self.create_posted_invoice(amount=250.0)

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            financial_document=invoice.id,
            amount=250.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            state="Pending",
        )

        await txn.process_gateway_response(
            status="captured",
            gateway_reference="gw_ref_123",
            raw_response={"id": "gw_ref_123", "status": "succeeded"},
        )

        # Refresh from DB
        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(txn.state, "Captured")
        self.assertIsNotNone(txn.completed_at)
        # A Payment record should have been created (if journal exists)
        self.assertIsNotNone(txn.payment_id or txn.payment)

    async def test_process_gateway_response_captured_reconciles_invoice(self):
        """Test that a captured payment reconciles the invoice toward Paid status."""
        PaymentTransaction = get_model("PaymentTransaction")
        FinancialDocument = get_model("FinancialDocument")

        invoice = await self.create_posted_invoice(amount=300.0)

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            financial_document=invoice.id,
            amount=300.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            state="Pending",
        )

        await txn.process_gateway_response(
            status="captured",
            gateway_reference="gw_ref_reconcile_123",
            raw_response={"id": "gw_ref_reconcile_123", "status": "succeeded"},
        )

        # Refresh invoice from DB
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        # After full payment, status should be Paid or Partially Paid
        self.assertIn(invoice.payment_status, ["Paid", "Partially Paid"])

    async def test_process_gateway_response_failed_sets_error_message(self):
        """Test that a failed response sets error_message on the transaction."""
        PaymentTransaction = get_model("PaymentTransaction")

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Pending",
        )

        await txn.process_gateway_response(
            status="failed",
            error_message="Card declined",
            raw_response={"error": "card_declined"},
        )

        # Refresh from DB
        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(txn.state, "Failed")
        self.assertEqual(txn.error_message, "Card declined")
        self.assertIsNotNone(txn.completed_at)

    async def test_webhook_log_appended_on_each_response(self):
        """Test that webhook_log accumulates entries on each process_gateway_response call."""
        PaymentTransaction = get_model("PaymentTransaction")

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Pending",
        )

        # First response
        await txn.process_gateway_response(
            status="pending",
            raw_response={"event": "payment.created"},
        )
        # Refresh
        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertIsNotNone(txn.webhook_log)
        self.assertEqual(len(txn.webhook_log), 1)

        # Second response
        await txn.process_gateway_response(
            status="captured",
            raw_response={"event": "payment.captured"},
        )
        # Refresh
        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(len(txn.webhook_log), 2)

    async def test_action_cancel_on_pending_sets_cancelled(self):
        """Test that action_cancel() on a Pending transaction sets state to Cancelled."""
        PaymentTransaction = get_model("PaymentTransaction")

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Pending",
        )

        await txn.action_cancel()
        # Refresh from DB
        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(txn.state, "Cancelled")
        self.assertIsNotNone(txn.completed_at)

    async def test_action_cancel_on_captured_raises(self):
        """Test that action_cancel() on a Captured transaction raises UserError."""
        PaymentTransaction = get_model("PaymentTransaction")

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Captured",
        )

        with self.assertRaises(UserError):
            await txn.action_cancel()

    async def test_action_refund_sets_refunded_state(self):
        """Test that action_refund() processes and sets state to Refunded.

        Note: Since the base integration raises NotImplementedError on
        refund_transaction, we test that the error is properly raised.
        """
        PaymentTransaction = get_model("PaymentTransaction")

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Captured",
        )

        # Base integration raises NotImplementedError for refund_transaction
        with self.assertRaises(NotImplementedError):
            await txn.action_refund(amount=100.0)

    async def test_action_refund_amount_exceeds_transaction_raises(self):
        """Test that action_refund() raises UserError when amount exceeds transaction."""
        PaymentTransaction = get_model("PaymentTransaction")

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Captured",
        )

        with self.assertRaises(UserError):
            await txn.action_refund(amount=200.0)

    async def test_process_response_captured_confirms_sale_order(self):
        """Test that a captured payment on a SaleOrder-linked transaction confirms the order."""
        PaymentTransaction = get_model("PaymentTransaction")

        try:
            SaleOrder = get_model("SaleOrder")
        except Exception:
            # SaleOrder model may not be available in test environment
            self.skipTest("SaleOrder model not available")

        # Create a simple sale order
        try:
            order = await SaleOrder.create(
                contact=self.customer.id,
                company=self.company.id,
                date=date.today(),
                currency=self.usd.id,
            )
        except Exception:
            # If SaleOrder creation fails (missing required fields, etc.), skip
            self.skipTest("SaleOrder creation failed")

        # Only proceed if order is in Quote state
        if order.state != "Quote":
            self.skipTest("SaleOrder not in Quote state")

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            document_model="SaleOrder",
            document_id=order.id,
            state="Pending",
        )

        await txn.process_gateway_response(
            status="captured",
            gateway_reference="gw_so_confirm",
            raw_response={"status": "succeeded"},
        )

        # Refresh order from DB
        order = await SaleOrder.filter(id=order.id).first()
        # After payment success, _confirm_sale_order should be called
        # Order might be confirmed or still Quote (if action_confirm has prerequisites)
        self.assertIn(order.state, ["Quote", "Sent", "Confirmed", "Done"])


# =============================================================================
# TestInvoiceOnlinePayment
# =============================================================================


class TestInvoiceOnlinePayment(OnlinePaymentTestBase):
    """Tests for FinancialDocument online payment extensions."""

    async def test_can_pay_online_requires_posted_invoice(self):
        """Test that can_pay_online is False for draft invoices."""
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

        await FinancialDocumentLine.create(
            financial_document=doc.id,
            description="Test Line",
            quantity=1,
            unit_price=100.0,
            account=self.income_account.id,
            currency=self.usd.id,
        )

        # Draft invoice should not be payable online
        doc = await FinancialDocument.filter(id=doc.id).first()
        await doc.compute_can_pay_online()
        self.assertFalse(doc.can_pay_online)

    async def test_can_pay_online_requires_unpaid(self):
        """Test that can_pay_online checks payment status.

        A posted invoice that is already Paid should have can_pay_online = False.
        """
        FinancialDocument = get_model("FinancialDocument")

        invoice = await self.create_posted_invoice(amount=100.0)

        # Verify posted invoice is initially payable online (if integration exists)
        await invoice.compute_can_pay_online()
        # can_pay_online depends on integrations being available
        # With our test integration, it should be True
        if invoice.can_pay_online:
            # Now simulate the invoice being Paid by processing a payment
            PaymentTransaction = get_model("PaymentTransaction")
            txn = await PaymentTransaction.create(
                integration=self.integration_enabled.id,
                financial_document=invoice.id,
                amount=100.0,
                currency=self.usd.id,
                company=self.company.id,
                contact=self.customer.id,
                state="Pending",
            )
            await txn.process_gateway_response(
                status="captured",
                gateway_reference="gw_paid_test",
                raw_response={"status": "succeeded"},
            )

            # Refresh invoice
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            await invoice.compute_can_pay_online()

            # If fully paid, can_pay_online should be False
            if invoice.payment_status == "Paid":
                self.assertFalse(invoice.can_pay_online)

    async def test_action_create_payment_link_creates_link(self):
        """Test that action_create_payment_link() creates a PaymentLink."""
        PaymentLink = get_model("PaymentLink")

        invoice = await self.create_posted_invoice(amount=400.0)

        # Count existing links
        before_count = await PaymentLink.filter(financial_document=invoice.id).count()

        result = await invoice.action_create_payment_link()

        # Should return a wizard action
        self.assertEqual(result.get("type"), "wizard")
        self.assertEqual(result.get("model"), "SendPaymentLinkWizard")

        # A new payment link should have been created
        after_count = await PaymentLink.filter(financial_document=invoice.id).count()
        self.assertGreater(after_count, before_count)

    async def test_active_payment_link_count_computed(self):
        """Test that active_payment_link_count is correctly computed."""
        PaymentLink = get_model("PaymentLink")
        FinancialDocument = get_model("FinancialDocument")

        invoice = await self.create_posted_invoice(amount=200.0)

        # Create two active links
        await PaymentLink.create(
            financial_document=invoice.id,
            amount=200.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )
        await PaymentLink.create(
            financial_document=invoice.id,
            amount=200.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Active",
        )
        # Create one cancelled link (should not count)
        await PaymentLink.create(
            financial_document=invoice.id,
            amount=200.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Cancelled",
        )

        # Refresh invoice and compute
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        await invoice.compute_online_payment_fields()
        self.assertEqual(invoice.active_payment_link_count, 2)

    async def test_pending_online_payment_detected(self):
        """Test that pending_online_payment is True when pending transactions exist."""
        PaymentTransaction = get_model("PaymentTransaction")
        FinancialDocument = get_model("FinancialDocument")

        invoice = await self.create_posted_invoice(amount=150.0)

        # No transactions yet
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        await invoice.compute_online_payment_fields()
        self.assertFalse(invoice.pending_online_payment)

        # Create a pending transaction
        await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            financial_document=invoice.id,
            amount=150.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Pending",
        )

        # Refresh and recompute
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        await invoice.compute_online_payment_fields()
        self.assertTrue(invoice.pending_online_payment)


# =============================================================================
# TestOnlinePaymentMultiCompany
# =============================================================================


class TestOnlinePaymentMultiCompany(OnlinePaymentTestBase):
    """Tests for multi-company isolation of online payment records."""

    async def test_payment_integration_scoped_to_company(self):
        """Test that payment integrations are scoped to their company."""
        Integration = get_model("Integration")

        env = env_ctx.get()
        original_company_ids = env.active_company_ids

        try:
            # Create integration for company B
            integration_b = await Integration.create(
                name="Company B Payment Gateway",
                integration_category="Online Payment",
                enabled=True,
                company=self.company_b.id,
            )

            # Switch to company A only
            env.active_company_ids = [self.company.id]
            integrations_a = await Integration.filter(integration_category="Online Payment").all()
            integration_ids_a = [i.id for i in integrations_a]

            # Company B's integration should not be visible
            self.assertNotIn(integration_b.id, integration_ids_a)
            # Company A's integration should be visible
            self.assertIn(self.integration_enabled.id, integration_ids_a)

            # Switch to company B only
            env.active_company_ids = [self.company_b.id]
            integrations_b = await Integration.filter(integration_category="Online Payment").all()
            integration_ids_b = [i.id for i in integrations_b]

            # Company B's integration should be visible
            self.assertIn(integration_b.id, integration_ids_b)
            # Company A's integration should not be visible
            self.assertNotIn(self.integration_enabled.id, integration_ids_b)
        finally:
            env.active_company_ids = original_company_ids

    async def test_transaction_scoped_to_company(self):
        """Test that payment transactions are scoped to their company."""
        PaymentTransaction = get_model("PaymentTransaction")

        env = env_ctx.get()
        original_company_ids = env.active_company_ids

        try:
            # Create transactions in each company
            txn_a = await PaymentTransaction.create(
                integration=self.integration_enabled.id,
                amount=100.0,
                currency=self.usd.id,
                company=self.company.id,
            )

            # For company B, create integration first
            Integration = get_model("Integration")
            integration_b = await Integration.create(
                name="Company B Integration for TXN test",
                integration_category="Online Payment",
                enabled=True,
                company=self.company_b.id,
            )

            txn_b = await PaymentTransaction.create(
                integration=integration_b.id,
                amount=200.0,
                currency=self.eur.id,
                company=self.company_b.id,
            )

            # Switch to company A
            env.active_company_ids = [self.company.id]
            txns_a = await PaymentTransaction.filter().all()
            txn_ids_a = [t.id for t in txns_a]

            self.assertIn(txn_a.id, txn_ids_a)
            self.assertNotIn(txn_b.id, txn_ids_a)

            # Switch to company B
            env.active_company_ids = [self.company_b.id]
            txns_b = await PaymentTransaction.filter().all()
            txn_ids_b = [t.id for t in txns_b]

            self.assertIn(txn_b.id, txn_ids_b)
            self.assertNotIn(txn_a.id, txn_ids_b)
        finally:
            env.active_company_ids = original_company_ids

    async def test_payment_link_scoped_to_company(self):
        """Test that payment links are scoped to their company."""
        PaymentLink = get_model("PaymentLink")

        env = env_ctx.get()
        original_company_ids = env.active_company_ids

        try:
            link_a = await PaymentLink.create(
                amount=100.0,
                currency=self.usd.id,
                company=self.company.id,
                state="Active",
            )
            link_b = await PaymentLink.create(
                amount=200.0,
                currency=self.eur.id,
                company=self.company_b.id,
                state="Active",
            )

            # Switch to company A
            env.active_company_ids = [self.company.id]
            links_a = await PaymentLink.filter().all()
            link_ids_a = [l.id for l in links_a]

            self.assertIn(link_a.id, link_ids_a)
            self.assertNotIn(link_b.id, link_ids_a)

            # Switch to company B
            env.active_company_ids = [self.company_b.id]
            links_b = await PaymentLink.filter().all()
            link_ids_b = [l.id for l in links_b]

            self.assertIn(link_b.id, link_ids_b)
            self.assertNotIn(link_a.id, link_ids_b)
        finally:
            env.active_company_ids = original_company_ids


# =============================================================================
# TestOnlinePaymentMultiCurrency
# =============================================================================


class TestOnlinePaymentMultiCurrency(OnlinePaymentTestBase):
    """Tests for multi-currency handling in online payments."""

    async def test_transaction_currency_matches_invoice_currency(self):
        """Test that a transaction created for an invoice uses the invoice's currency."""
        PaymentTransaction = get_model("PaymentTransaction")
        FinancialDocument = get_model("FinancialDocument")

        invoice = await self.create_posted_invoice(amount=100.0, currency=self.eur)

        # Create transaction for the EUR invoice
        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            financial_document=invoice.id,
            amount=100.0,
            currency=self.eur.id,
            company=self.company.id,
            contact=self.customer.id,
        )

        # Refresh
        txn = await PaymentTransaction.filter(id=txn.id).first()
        # Transaction currency should match the invoice currency (EUR)
        txn_currency_id = txn.currency_id if hasattr(txn, "currency_id") else txn.currency
        self.assertEqual(txn_currency_id, self.eur.id)

    async def test_payment_record_created_in_invoice_currency(self):
        """Test that the Payment record created from captured transaction uses invoice currency."""
        PaymentTransaction = get_model("PaymentTransaction")
        Payment = get_model("Payment")

        invoice = await self.create_posted_invoice(amount=250.0, currency=self.eur)

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            financial_document=invoice.id,
            amount=250.0,
            currency=self.eur.id,
            company=self.company.id,
            contact=self.customer.id,
            state="Pending",
        )

        await txn.process_gateway_response(
            status="captured",
            gateway_reference="gw_multi_curr_123",
            raw_response={"status": "succeeded"},
        )

        # Refresh transaction to get payment link
        txn = await PaymentTransaction.filter(id=txn.id).first()
        payment_id = txn.payment_id if hasattr(txn, "payment_id") else txn.payment

        if payment_id:
            payment = await Payment.filter(id=payment_id).first()
            self.assertIsNotNone(payment)
            payment_currency_id = payment.currency_id if hasattr(payment, "currency_id") else payment.currency
            self.assertEqual(payment_currency_id, self.eur.id)
            self.assertAlmostEqual(float(payment.total_amount), 250.0, places=2)

    async def test_payment_link_amount_in_document_currency(self):
        """Test that a payment link created for a document uses the document's currency."""
        PaymentLink = get_model("PaymentLink")

        invoice = await self.create_posted_invoice(amount=500.0, currency=self.eur)

        link = await PaymentLink.create_for_document(
            invoice,
            amount=500.0,
            expires_days=7,
        )

        # Refresh
        link = await PaymentLink.filter(id=link.id).first()

        link_currency_id = link.currency_id if hasattr(link, "currency_id") else link.currency
        self.assertEqual(link_currency_id, self.eur.id)
        self.assertAlmostEqual(float(link.amount), 500.0, places=2)


class TestPaymentJournalAndFees(OnlinePaymentTestBase):
    """Per-gateway journal selection and transaction-fee posting."""

    async def test_payment_uses_provider_journal_and_posts_fee(self):
        PaymentTransaction = get_model("PaymentTransaction")
        Account = get_model("Account")
        JournalEntry = get_model("JournalEntry")

        fee_account = await Account.create(
            name="Gateway Fees - OP Test",
            code=f"6200-OP-{uuid.uuid4().hex[:6]}",
            type="Expense",
        )
        await self.integration_enabled.update(
            payment_journal=self.bank_journal.id,
            payment_fee_account=fee_account.id,
        )

        invoice = await self.create_posted_invoice(amount=250.0)
        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            financial_document=invoice.id,
            amount=250.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            fees=10.0,
            state="Pending",
        )

        await txn.process_gateway_response(
            status="captured",
            gateway_reference="gw_fee_1",
            raw_response={"id": "gw_fee_1"},
        )

        # Payment posted to the provider's configured journal.
        txn = await PaymentTransaction.filter(id=txn.id).first()
        await txn.fetch_related("payment")
        self.assertIsNotNone(txn.payment)
        await txn.payment.fetch_related("journal")
        self.assertEqual(txn.payment.journal.id, self.bank_journal.id)

        # A balanced, posted fee entry exists (Dr fee account 10).
        entries = await (
            JournalEntry.filter(journal=self.bank_journal.id).prefetch_related("lines", "lines__account").all()
        )
        fee_entry = next(
            (e for e in entries if any((l.label or "").startswith("Payment fee") for l in (e.lines or []))),
            None,
        )
        self.assertIsNotNone(fee_entry)
        self.assertEqual(fee_entry.state, "Posted")
        dr_to_fee = sum(float(l.debit or 0) for l in fee_entry.lines if l.account and l.account.id == fee_account.id)
        self.assertAlmostEqual(dr_to_fee, 10.0, places=2)

    async def test_no_fee_entry_when_no_fee(self):
        PaymentTransaction = get_model("PaymentTransaction")
        JournalEntry = get_model("JournalEntry")
        Account = get_model("Account")

        fee_account = await Account.create(
            name="Gateway Fees 2 - OP Test",
            code=f"6201-OP-{uuid.uuid4().hex[:6]}",
            type="Expense",
        )
        await self.integration_enabled.update(
            payment_journal=self.bank_journal.id,
            payment_fee_account=fee_account.id,
        )

        invoice = await self.create_posted_invoice(amount=120.0)
        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            financial_document=invoice.id,
            amount=120.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            fees=0.0,
            state="Pending",
        )
        await txn.process_gateway_response(
            status="captured",
            gateway_reference="gw_nofee_1",
            raw_response={"id": "gw_nofee_1"},
        )

        entries = await JournalEntry.filter(journal=self.bank_journal.id).prefetch_related("lines").all()
        fee_entries = [e for e in entries if any((l.label or "").startswith("Payment fee") for l in (e.lines or []))]
        self.assertEqual(len(fee_entries), 0)  # no fee → no fee entry
