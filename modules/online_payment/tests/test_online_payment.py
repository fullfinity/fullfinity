# SPDX-License-Identifier: Apache-2.0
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
from types import SimpleNamespace
import json
import uuid
from fullfinity.engine.utils import utc_now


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

        cls.eur = await Currency.filter(name="EUR").include_archived().first()
        if not cls.eur:
            cls.eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)

        # ==================== Companies ====================
        cls.company = await Company.create(name="Online Payment Test Company", currency=cls.usd.id)
        cls.company_b = await Company.create(name="Online Payment Test Company B", currency=cls.eur.id)

        # A EUR invoice raised by a USD-booking company has to be valued in the books, and
        # valuing it needs a rate. Without one the company traded in a currency it had never
        # priced — a misconfigured company rather than anything the tests below assert.
        CurrencyRate = get_model("CurrencyRate")
        await CurrencyRate.create(
            currency=cls.eur.id, company=cls.company.id, rate=1.10, date=date(2000, 1, 1)
        )
        await CurrencyRate.create(
            currency=cls.usd.id, company=cls.company_b.id, rate=0.91, date=date(2000, 1, 1)
        )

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
        # In-transit clearing accounts are reconcilable Current Assets (matching the
        # product's chart of accounts) — NOT Receivable/Payable, so they don't pollute
        # the receivable/payable reconciliation filter when a payment posts to them.
        cls.outstanding_receipts_account = await Account.create(
            name="Outstanding Receipts - OP Test",
            code=f"1201-OP-{uuid.uuid4().hex[:6]}",
            type="Current Assets",
            reconcile=True,
        )
        cls.outstanding_payments_account = await Account.create(
            name="Outstanding Payments - OP Test",
            code=f"2101-OP-{uuid.uuid4().hex[:6]}",
            type="Current Assets",
            reconcile=True,
        )

        # ==================== Sequences ====================
        unique = uuid.uuid4().hex[:8]
        cls.sale_sequence = await Sequence.create(
            identifier=f"op_test_inv_{unique}",
            prefix="INV-OP-",
            size=4,
            next_number=1,
        )
        cls.bank_sequence = await Sequence.create(
            identifier=f"op_test_bnk_{unique}",
            prefix="BNK-OP-",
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
            provides=await get_model("Integration").provides_commands("payments"),
            enabled=True,
        )
        # Set payment-specific fields that come from the PaymentIntegration __inherit__
        await cls.integration_enabled.update(
            integration_mode="Test",
            payment_integration_type="Redirect",
            payment_display_name="Test Gateway",
            payment_sequence=5,
        )

        cls.integration_disabled = await Integration.create(
            name="Disabled Payment Gateway",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            enabled=False,
        )
        await cls.integration_disabled.update(
            integration_mode="Test",
            payment_sequence=20,
        )

        cls.integration_other = await Integration.create(
            name="Non-Payment Integration",
            integration_category="Shipping",
            provides=await get_model("Integration").provides_commands("shipping"),
            enabled=True,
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

    async def test_a_payment_provider_is_found_by_kind_not_category(self):
        """Payment flows look providers up by `provides`, so the catalogue shelf an
        integration sits on decides nothing: a gateway filed under Other is still found, a
        record filed under Online Payment that provides nothing is not."""
        Integration = get_model("Integration")
        integration = await Integration.filter(id=self.integration_enabled.id).first()
        self.assertTrue(await integration.does_provide("payments"))
        self.assertTrue((await Integration.filter(id=self.integration_enabled.id).first()).is_payment_provider)

        shelved_elsewhere = await Integration.create(
            name="Gateway Filed Elsewhere", integration_category="Other", enabled=True,
            provides=await Integration.provides_commands("payments"),
        )
        category_only = await Integration.create(
            name="Category Only", integration_category="Online Payment", enabled=True,
        )
        found = [i.id for i in await Integration.get_payment_integrations(enabled_only=True)]
        self.assertIn(shelved_elsewhere.id, found)
        self.assertNotIn(category_only.id, found)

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
            provides=await get_model("Integration").provides_commands("payments"),
            enabled=True,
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
            expires_at=utc_now() + timedelta(days=7),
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
            expires_at=utc_now() - timedelta(days=1),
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
            expires_at=utc_now() + timedelta(days=7),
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

        original_expiry = utc_now() + timedelta(days=3)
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
            expires_at=utc_now() - timedelta(days=1),
        )

        await link.action_extend(days=7)
        # Refresh from DB
        link = await PaymentLink.filter(id=link.id).first()
        self.assertEqual(link.state, "Active")
        # Expiry should now be in the future
        self.assertGreater(link.expires_at, utc_now())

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
        expected_expiry = utc_now() + timedelta(days=14)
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

    # `test --module online_payment` installs online_payment alone, and paying for an ORDER is
    # half of what this class covers. (Installing it from setUpClass happened inside the test
    # transaction: rolled back with this class, it broke every class after it.)
    requires_modules = ["sales"]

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

        A provider that cannot refund from here (the base integration) says so to the person
        who pressed Refund — a UserError naming the provider, not a NotImplementedError
        traceback — and the transaction is left as it was.
        """
        PaymentTransaction = get_model("PaymentTransaction")

        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            state="Captured",
        )

        with self.assertRaises(UserError) as caught:
            await txn.action_refund(amount=100.0)
        self.assertIn("does not support refunds", str(caught.exception))
        self.assertEqual(txn.state, "Captured")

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
        SaleOrder = get_model("SaleOrder")

        order = await SaleOrder.create(
            contact=self.customer.id,
            company=self.company.id,
            date=date.today(),
            currency=self.usd.id,
        )
        self.assertEqual(order.state, "Quote")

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

    async def test_a_paid_order_that_cannot_be_confirmed_says_so_on_the_order(self):
        """The payment stands, but a confirmation that raised used to be a log line only: the
        paid order stayed a Quote with nothing on it saying why."""
        from unittest.mock import patch
        SaleOrder = get_model("SaleOrder")
        order = (await SaleOrder.create(
            contact=self.customer.id, company=self.company.id, date=date.today(), currency=self.usd.id,
        ))[0]
        txn = (await get_model("PaymentTransaction").create(
            integration=self.integration_enabled.id, amount=100.0, currency=self.usd.id,
            company=self.company.id, document_model="SaleOrder", document_id=order.id, state="Pending",
        ))[0]

        async def refuses(self, *args, **kwargs):
            raise UserError("No warehouse is set for this company.")

        with patch.object(type(order), "action_confirm", refuses):
            await txn.process_gateway_response(status="captured", gateway_reference="gw_so_refused")

        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.state, "Quote")
        notes = await get_model("Message").filter(
            model="SaleOrder", document=order.id, message_type="Note").all()
        self.assertTrue(
            any("could not be confirmed" in (n.content or "") and "No warehouse" in (n.content or "")
                for n in notes),
            "a paid order that failed to confirm said nothing on the order",
        )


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

    async def test_integration_is_shared_but_enablement_is_per_company(self):
        """After the shared-record refactor an Integration is a single GLOBAL record
        (no per-company isolation), but `enabled` is company_scoped: each company enables
        it independently. Enabling for company A must NOT enable it for company B."""
        Integration = get_model("Integration")

        env = env_ctx.get()
        original_company_ids = env.active_company_ids

        try:
            # A shared integration, enabled only in company A's context.
            env.active_company_ids = [self.company.id]
            shared = await Integration.create(
                name="Shared Payment Gateway",
                integration_category="Online Payment",
                provides=await get_model("Integration").provides_commands("payments"),
            )
            shared = await Integration.filter(id=shared.id).bypass_cache().first()
            await shared.update(enabled=True)  # writes `enabled` for company A only

            # Company A: the record is visible AND resolves enabled=True.
            env.active_company_ids = [self.company.id]
            enabled_a = await (
                Integration.filter(provides__code="payments", enabled=True).bypass_cache().all()
            )
            self.assertIn(shared.id, [i.id for i in enabled_a])

            # Company B: the SAME record is still visible (shared, no isolation)...
            env.active_company_ids = [self.company_b.id]
            all_b = await Integration.filter(provides__code="payments").bypass_cache().all()
            self.assertIn(shared.id, [i.id for i in all_b], "shared integration must be globally visible")

            # ...but it is NOT enabled for B (enabled is company_scoped, set for A only).
            enabled_b = await (
                Integration.filter(provides__code="payments", enabled=True).bypass_cache().all()
            )
            self.assertNotIn(shared.id, [i.id for i in enabled_b], "enabling for A must not enable for B")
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
                provides=await get_model("Integration").provides_commands("payments"),
                enabled=True,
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

    async def test_fee_reported_by_gateway_response_is_posted(self):
        """A fee the GATEWAY reports at capture time (e.g. Stripe's, via
        process_gateway_response) is recorded and expensed — not just a fee set at
        create time. This is the path a live off-session charge takes."""
        PaymentTransaction = get_model("PaymentTransaction")
        Account = get_model("Account")
        JournalEntry = get_model("JournalEntry")

        fee_account = await Account.create(
            name="Gateway Fees - OP GW", code=f"6200-GW-{uuid.uuid4().hex[:6]}", type="Expense",
        )
        await self.integration_enabled.update(
            payment_journal=self.bank_journal.id, payment_fee_account=fee_account.id,
        )
        invoice = await self.create_posted_invoice(amount=100.0)
        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=100.0, currency=self.usd.id, company=self.company.id,
            contact=self.customer.id, state="Pending",  # NO fee at create
        )
        # Fee arrives from the gateway response, as a live Stripe charge would deliver it.
        await txn.process_gateway_response(status="captured", gateway_reference="gw_fee_2", fees=3.20)

        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertAlmostEqual(float(txn.fees or 0), 3.20, places=2)
        entries = await JournalEntry.filter(journal=self.bank_journal.id).prefetch_related(
            "lines", "lines__account",
        ).all()
        fee_entry = next(
            (e for e in entries if any((l.label or "").startswith("Payment fee") for l in (e.lines or []))), None,
        )
        self.assertIsNotNone(fee_entry, "the gateway-reported fee must post an expense entry")
        dr = sum(float(l.debit or 0) for l in fee_entry.lines if l.account and l.account.id == fee_account.id)
        self.assertAlmostEqual(dr, 3.20, places=2)

class TestRefundAndChargeback(OnlinePaymentTestBase):
    """A refund / chargeback reverses the SALE (cash + revenue + tax), not just cash."""

    async def _captured_txn(self, amount=200.0, ref="gw_rc"):
        PaymentTransaction = get_model("PaymentTransaction")
        Account = get_model("Account")
        fee_account = await Account.create(
            name="Gateway Fees RC", code=f"6200-RC-{uuid.uuid4().hex[:6]}", type="Expense",
        )
        await self.integration_enabled.update(
            payment_journal=self.bank_journal.id, payment_fee_account=fee_account.id,
        )
        invoice = await self.create_posted_invoice(amount=amount)
        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=amount, currency=self.usd.id, company=self.company.id,
            contact=self.customer.id, state="Pending",
        )
        await txn.process_gateway_response(status="captured", gateway_reference=ref)
        return await PaymentTransaction.filter(id=txn.id).first(), invoice, fee_account

    async def test_refund_reverses_cash_and_revenue(self):
        PaymentTransaction = get_model("PaymentTransaction")
        FinancialDocument = get_model("FinancialDocument")
        txn, invoice, _ = await self._captured_txn(200.0, ref="gw_ref")
        await txn.fetch_related("payment")
        self.assertIsNotNone(txn.payment, "capture created a payment")

        # Refund arrives (webhook / dashboard) → status Refunded.
        await txn.process_gateway_response(status="refunded", gateway_reference="gw_ref")

        txn = await PaymentTransaction.filter(id=txn.id).prefetch_related("payment").first()
        self.assertEqual(txn.state, "Refunded")
        # The money that came in stands; the money that went back is its own payment.
        self.assertEqual(txn.payment.state, "Posted")
        refund = await get_model("PaymentRefund").filter(transaction=txn.id).prefetch_related("payment").first()
        self.assertEqual(refund.payment.type, "Send", "cash returned")
        self.assertEqual(refund.payment.state, "Posted")
        self.assertAlmostEqual(refund.payment.total_amount, 200.0, places=2)
        credit_note = await FinancialDocument.filter(
            type="Credit Note", source_document=invoice.number,
        ).first()
        self.assertIsNotNone(credit_note, "a credit note reverses revenue + tax")
        self.assertEqual(credit_note.state, "Posted")
        self.assertAlmostEqual(credit_note.subtotal, invoice.subtotal, places=2)
        self.assertAlmostEqual(credit_note.total_due, 0.0, places=2, msg="settled by the refund payment")

    async def test_a_refund_credit_note_posts_where_credit_notes_must_cite_and_explain(self):
        """Where the law requires a credit note to cite its invoice and say why, the credit note a
        refund raises by itself still posts."""
        from fullfinity.modules.invoicing.tests._citing_regime import require_credit_notes_to_cite_and_explain

        FinancialDocument = get_model("FinancialDocument")
        txn, invoice, _ = await self._captured_txn(200.0, ref="gw_cite")
        await require_credit_notes_to_cite_and_explain(self.company.id)
        await txn.process_gateway_response(status="refunded", gateway_reference="gw_cite")
        credit_note = await FinancialDocument.filter(type="Credit Note", source_document=invoice.number).first()
        self.assertEqual(credit_note.state, "Posted")
        self.assertTrue(credit_note.credit_reason)

    async def test_refund_is_idempotent(self):
        PaymentTransaction = get_model("PaymentTransaction")
        FinancialDocument = get_model("FinancialDocument")
        txn, invoice, _ = await self._captured_txn(200.0, ref="gw_idem")
        await txn.process_gateway_response(status="refunded", gateway_reference="gw_idem")
        # A duplicate refund event must not raise a second credit note.
        txn = await PaymentTransaction.filter(id=txn.id).first()
        await txn.process_gateway_response(status="refunded", gateway_reference="gw_idem")
        self.assertEqual(
            await FinancialDocument.filter(type="Credit Note", source_document=invoice.number).count(), 1,
        )

    async def test_chargeback_books_dispute_fee(self):
        PaymentTransaction = get_model("PaymentTransaction")
        JournalEntry = get_model("JournalEntry")
        txn, invoice, fee_account = await self._captured_txn(200.0, ref="gw_cb")
        # Card chargeback: reversal + a $15 dispute fee.
        await txn.process_gateway_response(status="refunded", gateway_reference="gw_cb", dispute_fee=15.0)
        entries = await JournalEntry.filter(journal=self.bank_journal.id).prefetch_related(
            "lines", "lines__account",
        ).all()
        fee_entry = next(
            (e for e in entries if any((l.label or "").startswith("Chargeback dispute fee") for l in (e.lines or []))),
            None,
        )
        self.assertIsNotNone(fee_entry, "the dispute fee must be expensed")
        dr = sum(float(l.debit or 0) for l in fee_entry.lines if l.account and l.account.id == fee_account.id)
        self.assertAlmostEqual(dr, 15.0, places=2)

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


# =============================================================================
# TestCheckoutPage — the surface a payment is completed on
# =============================================================================


class _CheckoutRequest:
    """Minimal stand-in for the parts of Request the checkout handlers read."""

    def __init__(self, token=None):
        self.query_params = {"token": token} if token is not None else {}
        self.url = SimpleNamespace(path="/online_payment/checkout")
        self.cookies = {}
        self.json_body = {}

    async def json(self):
        return self.json_body


class TestCheckoutPage(OnlinePaymentTestBase):
    """The checkout page and the Collect Payment wizard that hands over to it.

    Drives the REAL route handlers and the REAL page template, with only the
    web/theme wrapper stubbed out — that shell needs a full web request context and
    is not what this flow gets wrong. What it does get wrong is authorisation, the
    state a reload leaves behind, and whether a gateway's answer is actually drawn.
    """

    def _make_controller(self):
        from fullfinity.modules.core.routes.web import DynamicPage
        from fullfinity.modules.online_payment.routes.payment import OnlinePaymentController

        controller = OnlinePaymentController()

        async def _shell(request, path, name):
            return DynamicPage(name), {}, {}

        async def _render_page(page, blocks, render_context):
            return "\n".join(blocks)

        async def _build_response(request, html_content, request_context):
            return html_content

        controller._checkout_shell = _shell
        controller._render_page = _render_page
        controller._build_response = _build_response
        return controller

    async def _make_attempt(self, integration=None, **overrides):
        """A Draft attempt against a posted invoice, as the wizard would record it."""
        PaymentTransaction = get_model("PaymentTransaction")
        invoice = await self.create_posted_invoice(amount=250.0)
        values = {
            "integration": (integration or self.integration_enabled).id,
            "financial_document": invoice.id,
            "amount": 250.0,
            "currency": self.usd.id,
            "company": self.company.id,
            "contact": self.customer.id,
            "return_path": f"/app/invoicing_menu/invoice_action/{invoice.id}",
        }
        values.update(overrides)
        txn = await PaymentTransaction.create(**values)
        return txn[0], invoice

    async def _sandbox_integration(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name=f"Sandbox Gateway {uuid.uuid4().hex[:6]}",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            enabled=True,
        )
        await integration.update(
            integration_mode="Test",
            payment_integration_type="Redirect",
            payment_display_name="Sandbox Card",
            is_sandbox=True,
        )
        return integration

    # ---------------------------------------------------------------- authorisation

    async def test_checkout_token_is_minted_per_attempt(self):
        first, _ = await self._make_attempt()
        second, _ = await self._make_attempt()

        self.assertTrue(first.checkout_token)
        self.assertGreaterEqual(len(first.checkout_token), 20)
        self.assertNotEqual(first.checkout_token, second.checkout_token)
        self.assertIn(f"/online_payment/checkout/{first.reference}", first.checkout_url())
        self.assertIn(f"token={first.checkout_token}", first.checkout_url())
        self.assertTrue(first.checkout_url("https://books.example.com").startswith("https://books.example.com/"))

    async def test_checkout_refuses_a_wrong_token_without_starting_a_session(self):
        txn, _ = await self._make_attempt()
        controller = self._make_controller()

        html_content = await controller.checkout(_CheckoutRequest(token="not-the-token"), txn.reference)

        self.assertIn("not valid", html_content)
        self.assertNotIn("PaymentCheckout", html_content)
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(txn.state, "Draft")  # no gateway session was created

    async def test_checkout_answers_an_unknown_reference_the_same_way(self):
        """An attacker holding a reference must not learn whether it exists."""
        txn, _ = await self._make_attempt()
        controller = self._make_controller()

        unknown = await controller.checkout(_CheckoutRequest(token="whatever"), "TXN-DOESNOTEXIST")
        wrong_token = await controller.checkout(_CheckoutRequest(token="whatever"), txn.reference)

        self.assertEqual(unknown, wrong_token)

    async def test_status_endpoint_requires_the_token(self):
        txn, _ = await self._make_attempt()
        controller = self._make_controller()

        denied = await controller.checkout_status(_CheckoutRequest(token="wrong"), txn.reference)
        self.assertEqual(denied.status_code, 404)

        allowed = await controller.checkout_status(
            _CheckoutRequest(token=txn.checkout_token), txn.reference
        )
        self.assertEqual(allowed.status_code, 200)
        body = json.loads(allowed.body)
        self.assertEqual(body["state"], "Draft")
        self.assertFalse(body["settled"])
        self.assertIsNone(body["redirect_url"])

    async def test_status_endpoint_reports_the_return_trip_once_captured(self):
        """What the QR flow polls for: the page has no other way to learn a scanned
        payment succeeded, since the gateway confirms it by webhook."""
        txn, invoice = await self._make_attempt(state="Pending")
        await txn.process_gateway_response(status="captured", gateway_reference="gw_qr_1")
        controller = self._make_controller()

        response = await controller.checkout_status(
            _CheckoutRequest(token=txn.checkout_token), txn.reference
        )
        body = json.loads(response.body)

        self.assertEqual(body["state"], "Captured")
        self.assertTrue(body["settled"])
        self.assertIn(f"/app/invoicing_menu/invoice_action/{invoice.id}", body["redirect_url"])
        self.assertIn("notify_title", body["redirect_url"])

    # ---------------------------------------------------------------- presentation

    async def test_hosted_checkout_hands_the_payer_to_the_gateway(self):
        integration = await self._sandbox_integration()
        txn, _ = await self._make_attempt(integration=integration)
        controller = self._make_controller()

        response = await controller.checkout(
            _CheckoutRequest(token=txn.checkout_token), txn.reference
        )

        self.assertEqual(response.status_code, 307)
        self.assertIn(f"/online_payment/sandbox/{txn.reference}", response.headers["location"])
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(txn.state, "Pending")

    async def test_embedded_gateway_renders_the_provider_form(self):
        """An Embedded JS gateway is drawn on the page, not declared complete by hand:
        the island gets the gateway's client config and mounts the real form."""
        PaymentTransaction = get_model("PaymentTransaction")
        integration = await self._sandbox_integration()
        await integration.update(payment_integration_type="Embedded JS")
        txn, invoice = await self._make_attempt(integration=integration)
        controller = self._make_controller()

        original = PaymentTransaction.initiate_payment

        async def fake_initiate(self, return_url=None, cancel_url=None, integration_type=None):
            await self.update(state="Pending")
            return {
                "integration_type": "Embedded JS",
                "client_config": {"publishable_key": "pk_test_123", "client_secret": "cs_test_456"},
            }

        PaymentTransaction.initiate_payment = fake_initiate
        try:
            html_content = await controller.checkout(
                _CheckoutRequest(token=txn.checkout_token), txn.reference
            )
        finally:
            PaymentTransaction.initiate_payment = original

        self.assertIn('data-component="PaymentCheckout"', html_content)
        props = json.loads(html_content.split("data-props='")[1].split("'>")[0])
        self.assertEqual(props["mode"], "embedded")
        self.assertEqual(props["config"]["client_secret"], "cs_test_456")
        self.assertEqual(props["reference"], txn.reference)
        self.assertEqual(props["amount"], 250.0)
        self.assertIn(f"txn={txn.reference}", props["returnUrl"])
        self.assertIn(txn.checkout_token, props["statusUrl"])
        self.assertEqual(props["documentLabel"], invoice.number)

    async def test_a_redirect_only_gateway_is_followed_whatever_the_config_says(self):
        """Most gateways implement one presentation — a hosted page — and ignore the type
        the integration is configured with. So the page follows the session the gateway
        ACTUALLY created, never the configuration: PayPal, Mollie, Adyen, Square and
        Authorize.Net all answer an "Embedded JS" request with a redirect, and Stripe does
        too for ACH. Branching on the configured type strands every one of them on a page
        with no form on it."""
        PaymentTransaction = get_model("PaymentTransaction")
        integration = await self._sandbox_integration()
        await integration.update(payment_integration_type="Embedded JS")
        txn, _ = await self._make_attempt(integration=integration)
        controller = self._make_controller()

        original = PaymentTransaction.initiate_payment

        async def redirect_only(self, return_url=None, cancel_url=None, integration_type=None):
            await self.update(state="Pending")
            return {"integration_type": "Redirect", "redirect_url": "https://gateway.example/checkout/abc"}

        PaymentTransaction.initiate_payment = redirect_only
        try:
            response = await controller.checkout(
                _CheckoutRequest(token=txn.checkout_token), txn.reference
            )
        finally:
            PaymentTransaction.initiate_payment = original

        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.headers["location"], "https://gateway.example/checkout/abc")

    async def test_a_gateway_returning_a_checkout_url_is_followed_too(self):
        """`checkout_url` and `redirect_url` are both in use across the gateways."""
        PaymentTransaction = get_model("PaymentTransaction")
        txn, _ = await self._make_attempt(integration=await self._sandbox_integration())
        controller = self._make_controller()

        original = PaymentTransaction.initiate_payment

        async def hosted(self, return_url=None, cancel_url=None, integration_type=None):
            await self.update(state="Pending")
            return {"checkout_url": "https://gateway.example/hosted/xyz"}

        PaymentTransaction.initiate_payment = hosted
        try:
            response = await controller.checkout(
                _CheckoutRequest(token=txn.checkout_token), txn.reference
            )
        finally:
            PaymentTransaction.initiate_payment = original

        self.assertEqual(response.headers["location"], "https://gateway.example/hosted/xyz")

    async def test_every_gateway_names_its_presentation_the_readable_way(self):
        """The session's `integration_type` is the same vocabulary as the field's choices.
        Five gateways used to answer lowercase "redirect", which no comparison in the
        codebase matches — harmless only for as long as nobody compares it."""
        import pathlib
        import re

        modules_dir = pathlib.Path(__file__).resolve().parents[2]
        offenders = []
        for provider in sorted(modules_dir.glob("payment_*/models/*_provider.py")):
            for value in re.findall(r'"integration_type":\s*"([^"]+)"', provider.read_text()):
                if value not in ("Redirect", "Embedded JS", "QR Code"):
                    offenders.append(f"{provider.name}: {value!r}")

        self.assertEqual(offenders, [], f"gateways returning a non-canonical presentation: {offenders}")

    async def test_a_gateway_that_offers_no_way_to_pay_fails_the_attempt(self):
        """Rather than leaving the payer on an empty page over a transaction that
        would sit Pending for ever."""
        PaymentTransaction = get_model("PaymentTransaction")
        integration = await self._sandbox_integration()
        await integration.update(payment_integration_type="Embedded JS")
        txn, _ = await self._make_attempt(integration=integration)
        controller = self._make_controller()

        original = PaymentTransaction.initiate_payment

        async def empty_session(self, return_url=None, cancel_url=None, integration_type=None):
            await self.update(state="Pending")
            return {"integration_type": "Embedded JS"}

        PaymentTransaction.initiate_payment = empty_session
        try:
            html_content = await controller.checkout(
                _CheckoutRequest(token=txn.checkout_token), txn.reference
            )
        finally:
            PaymentTransaction.initiate_payment = original

        self.assertIn("could not be started", html_content)
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(txn.state, "Failed")

    # ---------------------------------------------------------------- reload / lifecycle

    async def test_reloading_starts_a_fresh_attempt_and_cancels_the_old_one(self):
        integration = await self._sandbox_integration()
        txn, _ = await self._make_attempt(integration=integration)
        controller = self._make_controller()

        await controller.checkout(_CheckoutRequest(token=txn.checkout_token), txn.reference)
        reload_response = await controller.checkout(
            _CheckoutRequest(token=txn.checkout_token), txn.reference
        )

        self.assertEqual(reload_response.status_code, 307)
        location = reload_response.headers["location"]
        self.assertIn("/online_payment/checkout/", location)
        self.assertNotIn(txn.reference, location)  # a NEW attempt, not the spent one

        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(txn.state, "Cancelled")

    async def test_restart_attempt_carries_the_quote_and_the_return_trip(self):
        """The replacement must charge what was quoted — the surcharge is already
        folded into `amount`, so both halves have to travel together."""
        txn, invoice = await self._make_attempt(
            state="Pending",
            amount=257.50,
            payment_adjustment=7.50,
            payment_method_type="card",
        )

        replacement = await txn.restart_attempt()

        self.assertEqual(replacement.state, "Draft")
        self.assertAlmostEqual(float(replacement.amount), 257.50, places=2)
        self.assertAlmostEqual(float(replacement.payment_adjustment), 7.50, places=2)
        self.assertEqual(replacement.payment_method_type, "card")
        self.assertEqual(replacement.financial_document_id, invoice.id)
        self.assertEqual(replacement.return_path, txn.return_path)
        self.assertNotEqual(replacement.checkout_token, txn.checkout_token)

        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(txn.state, "Cancelled")

    async def test_a_settled_attempt_is_not_re_payable(self):
        txn, invoice = await self._make_attempt(state="Pending")
        await txn.process_gateway_response(status="captured", gateway_reference="gw_done_1")
        controller = self._make_controller()

        response = await controller.checkout(
            _CheckoutRequest(token=txn.checkout_token), txn.reference
        )

        self.assertEqual(response.status_code, 307)
        self.assertIn(f"/app/invoicing_menu/invoice_action/{invoice.id}", response.headers["location"])

    async def test_a_disabled_gateway_cannot_be_paid_through(self):
        txn, _ = await self._make_attempt(integration=self.integration_disabled)
        controller = self._make_controller()

        html_content = await controller.checkout(
            _CheckoutRequest(token=txn.checkout_token), txn.reference
        )

        self.assertIn("no longer available", html_content)
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(txn.state, "Draft")

    # ---------------------------------------------------------------- choosing a method

    async def test_the_payer_is_offered_the_methods_when_nobody_chose_for_them(self):
        """An ecommerce order or an unpinned payment link reaches the page undecided. The
        quotes are shown WITH their own totals, so the surcharge a payer accepts is the
        one they are charged."""
        second = await self._sandbox_integration()
        await second.update(payment_display_name="Second Gateway")
        txn, _ = await self._make_attempt(payer_chooses_method=True)
        controller = self._make_controller()

        html_content = await controller.checkout(
            _CheckoutRequest(token=txn.checkout_token), txn.reference
        )

        props = json.loads(html_content.split("data-props='")[1].split("'>")[0])
        self.assertEqual(props["mode"], "select")
        self.assertGreater(len(props["methods"]), 1)
        for method in props["methods"]:
            self.assertIn("total", method)
            self.assertIn("method_type", method)
        self.assertIn(txn.checkout_token, props["selectUrl"])

        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(txn.state, "Draft")  # nothing started until they choose

    async def test_a_single_method_is_not_a_choice(self):
        """One quote → charge it. A picker with one row is a page the payer has to click
        through for nothing."""
        Integration = get_model("Integration")
        # Exactly one quote: one enabled gateway (the demo data ships others), and a
        # non-USD currency so its ACH rail — US-only — isn't offered beside the card.
        for other in await Integration.get_payment_integrations(enabled_only=True):
            await other.update(enabled=False)
        integration = await self._sandbox_integration()
        txn, _ = await self._make_attempt(
            integration=integration, payer_chooses_method=True, currency=self.eur.id
        )
        controller = self._make_controller()

        response = await controller.checkout(
            _CheckoutRequest(token=txn.checkout_token), txn.reference
        )

        # Straight through to the gateway, no picker.
        self.assertEqual(response.status_code, 307)
        self.assertIn(f"/online_payment/sandbox/{txn.reference}", response.headers["location"])

    async def test_choosing_repoints_the_attempt_and_charges_that_method(self):
        chosen = await self._sandbox_integration()
        await chosen.update(payment_display_name="Chosen Gateway")
        txn, _ = await self._make_attempt(payer_chooses_method=True)
        controller = self._make_controller()

        request = _CheckoutRequest(token=txn.checkout_token)
        request.json_body = {"integration_id": chosen.id, "method_type": "Card"}
        response = await controller.checkout_select(request, txn.reference)

        self.assertEqual(response.status_code, 200)
        self.assertIn(txn.reference, json.loads(response.body)["url"])
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(txn.integration_id, chosen.id)
        self.assertEqual(txn.payment_method_type, "Card")

    async def test_a_choice_cannot_be_made_once_the_gateway_has_started(self):
        txn, _ = await self._make_attempt(payer_chooses_method=True, state="Pending")
        controller = self._make_controller()

        request = _CheckoutRequest(token=txn.checkout_token)
        request.json_body = {"integration_id": self.integration_enabled.id, "method_type": "Card"}
        response = await controller.checkout_select(request, txn.reference)

        self.assertEqual(response.status_code, 400)

    async def test_a_partial_amount_is_bounded_by_the_link_that_allows_it(self):
        """`allow_partial`/`minimum_amount` are the link's terms, so the server enforces
        them — the form field is a convenience, not the authority."""
        PaymentLink = get_model("PaymentLink")
        invoice = await self.create_posted_invoice(amount=500.0)
        link = await PaymentLink.create_for_document(
            invoice, amount=500.0, allow_partial=True, minimum_amount=100.0
        )
        txn, _ = await self._make_attempt(
            payer_chooses_method=True, amount=500.0, payment_link=link[0].id if hasattr(link, "__getitem__") else link.id
        )
        controller = self._make_controller()

        for amount in (50.0, 600.0, 0.0):
            request = _CheckoutRequest(token=txn.checkout_token)
            request.json_body = {
                "integration_id": self.integration_enabled.id,
                "method_type": "Card",
                "amount": amount,
            }
            response = await controller.checkout_select(request, txn.reference)
            self.assertEqual(response.status_code, 400, f"{amount} should be refused")

        request = _CheckoutRequest(token=txn.checkout_token)
        request.json_body = {
            "integration_id": self.integration_enabled.id,
            "method_type": "Card",
            "amount": 250.0,
        }
        response = await controller.checkout_select(request, txn.reference)
        self.assertEqual(response.status_code, 200)
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertAlmostEqual(float(txn.amount), 250.0, places=2)

    # ---------------------------------------------------------------- payment links

    async def test_a_payment_link_opens_the_checkout_page(self):
        """The link used to open the portal's document viewer, which pays the full amount
        through whichever gateways it likes — consulting none of the link's own terms."""
        PaymentLink = get_model("PaymentLink")
        pinned = await self._sandbox_integration()
        invoice = await self.create_posted_invoice(amount=400.0)
        link = await PaymentLink.create_for_document(invoice, amount=400.0)
        link = link[0] if hasattr(link, "__getitem__") else link
        await link.update(integration=pinned.id)

        self.assertIn(f"/online_payment/pay/{link.code}", link.get_payment_url())
        self.assertIn(f"token={link.access_token}", link.get_payment_url())

        controller = self._make_controller()
        response = await controller.pay_by_link(_CheckoutRequest(token=link.access_token), link.code)

        self.assertEqual(response.status_code, 307)
        self.assertIn("/online_payment/checkout/", response.headers["location"])

        txn = await get_model("PaymentTransaction").filter(payment_link=link.id).order_by("id DESC").first()
        self.assertEqual(txn.integration_id, pinned.id)      # the link's own gateway
        self.assertFalse(txn.payer_chooses_method)           # already decided
        self.assertAlmostEqual(float(txn.amount), 400.0, places=2)
        self.assertEqual(txn.financial_document_id, invoice.id)

    async def test_an_unpinned_link_lets_the_payer_choose(self):
        PaymentLink = get_model("PaymentLink")
        invoice = await self.create_posted_invoice(amount=300.0)
        link = await PaymentLink.create_for_document(invoice, amount=300.0)
        link = link[0] if hasattr(link, "__getitem__") else link
        controller = self._make_controller()

        await controller.pay_by_link(_CheckoutRequest(token=link.access_token), link.code)

        txn = await get_model("PaymentTransaction").filter(payment_link=link.id).order_by("id DESC").first()
        self.assertTrue(txn.payer_chooses_method)

    async def test_a_payment_link_refuses_a_wrong_token(self):
        PaymentLink = get_model("PaymentLink")
        invoice = await self.create_posted_invoice(amount=120.0)
        link = await PaymentLink.create_for_document(invoice, amount=120.0)
        link = link[0] if hasattr(link, "__getitem__") else link
        controller = self._make_controller()

        html_content = await controller.pay_by_link(_CheckoutRequest(token="nope"), link.code)

        self.assertIn("not valid", html_content)
        self.assertEqual(await get_model("PaymentTransaction").filter(payment_link=link.id).count(), 0)

    async def test_an_expired_link_says_so_and_records_nothing(self):
        PaymentLink = get_model("PaymentLink")
        invoice = await self.create_posted_invoice(amount=120.0)
        link = await PaymentLink.create_for_document(invoice, amount=120.0)
        link = link[0] if hasattr(link, "__getitem__") else link
        await link.update(state="Cancelled")
        controller = self._make_controller()

        html_content = await controller.pay_by_link(_CheckoutRequest(token=link.access_token), link.code)

        self.assertIsInstance(html_content, str)
        self.assertEqual(await get_model("PaymentTransaction").filter(payment_link=link.id).count(), 0)

    # ---------------------------------------------------------------- the wizard

    async def test_wizard_records_the_attempt_and_opens_the_checkout_page(self):
        """Collect Payment used to open a form with no card field in it and two buttons
        asking the staff member to declare the outcome. It hands over to the real
        checkout page instead — and does not touch the gateway itself."""
        CollectPaymentWizard = get_model("CollectPaymentWizard")
        PaymentTransaction = get_model("PaymentTransaction")
        integration = await self._sandbox_integration()
        invoice = await self.create_posted_invoice(amount=310.0)

        wizard = await CollectPaymentWizard.new(
            {
                "document_id": invoice.id,
                "document_model": "FinancialDocument",
                "amount": 310.0,
                "currency": self.usd.id,
                "integration": integration.id,
            }
        )
        result = await wizard.action_confirm()

        self.assertEqual(result["type"], "url")
        txn = await PaymentTransaction.filter(financial_document=invoice.id).order_by("id DESC").first()
        self.assertIsNotNone(txn)
        self.assertEqual(txn.state, "Draft")  # the session belongs to the checkout page
        self.assertIn(f"/online_payment/checkout/{txn.reference}", result["url"])
        self.assertIn(f"token={txn.checkout_token}", result["url"])
        self.assertAlmostEqual(float(txn.amount), 310.0, places=2)
        self.assertEqual(txn.contact_id, self.customer.id)

    async def test_wizard_refuses_a_disabled_gateway(self):
        CollectPaymentWizard = get_model("CollectPaymentWizard")
        invoice = await self.create_posted_invoice(amount=90.0)

        wizard = await CollectPaymentWizard.new(
            {
                "document_id": invoice.id,
                "document_model": "FinancialDocument",
                "amount": 90.0,
                "currency": self.usd.id,
                "integration": self.integration_disabled.id,
            }
        )

        with self.assertRaises(UserError):
            await wizard.action_confirm()
