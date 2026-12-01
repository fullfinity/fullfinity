# SPDX-License-Identifier: Apache-2.0
"""ACH bank-debit lifecycle tests (provider-agnostic, via the built-in sandbox gateway).

ACH differs from card rails in two structural ways this suite pins down:

1. Delayed, reversible settlement — a debit is *submitted* (Settling, funds recorded
   against the in-transit account so the invoice reads paid), *settles* later
   (Captured), and can be *returned* by the bank days after that (Returned), which
   reverses the already-recorded payment and re-opens the invoice.
2. A stored bank mandate (PaymentToken, payment_method_type="ach") that must be
   verified before it can be charged off-session, and is revoked on a hard return.

These exercise the reusable capability layer in online_payment, not a specific
provider — the sandbox integration implements the same hooks Stripe/Authorize.Net do.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module online_payment -k ach
"""

from fullfinity.engine.base import get_model, UserError

from fullfinity.modules.online_payment.tests.test_online_payment import OnlinePaymentTestBase


class ACHTestBase(OnlinePaymentTestBase):
    """Adds a sandbox integration that implements the ACH hooks."""

    async def make_sandbox_ach_integration(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Sandbox ACH Gateway",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            enabled=True,
        )
        await integration.update(
            integration_mode="Test",
            is_sandbox=True,
            payment_journal=self.bank_journal.id,
        )
        return await Integration.filter(id=integration.id).first()

    async def make_ach_token(self, verification_status="Verified", state="Active"):
        PaymentToken = get_model("PaymentToken")
        integration = await self.make_sandbox_ach_integration()
        token = await PaymentToken.create(
            token_reference=f"SANDBOX-ACH-{verification_status}-{state}",
            integration=integration.id,
            contact=self.customer.id,
            company=self.company.id,
            payment_method_type="ach",
            payment_method_details={"bank_name": "Sandbox Bank", "last4": "6789", "account_type": "checking"},
            verification_status=verification_status,
            state=state,
        )
        return await PaymentToken.filter(id=token.id).first(), integration


class TestACHSettlementLifecycle(ACHTestBase):
    async def test_submit_records_payment_in_transit_and_marks_invoice_paid(self):
        """A submitted ACH debit (Settling) records the Payment against the in-transit
        (Outstanding Receipts) account — NOT Bank — and the invoice reads as paid."""
        PaymentTransaction = get_model("PaymentTransaction")
        FinancialDocument = get_model("FinancialDocument")
        integration = await self.make_sandbox_ach_integration()

        invoice = await self.create_posted_invoice(amount=400.0)
        txn = await PaymentTransaction.create(
            integration=integration.id,
            financial_document=invoice.id,
            amount=400.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            is_ach=True,
            payment_method_type="ach",
            state="Pending",
        )

        await txn.process_gateway_response(
            status="settling",
            gateway_reference="SANDBOX-ACHTXN-1",
            raw_response={"status": "processing"},
        )

        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(txn.state, "Settling")
        self.assertIsNotNone(txn.payment_id or txn.payment)
        self.assertIsNone(txn.settled_at)  # not settled yet

        # Payment posted to the in-transit account, not the bank account.
        await txn.fetch_related("payment", "payment__entry", "payment__entry__lines", "payment__entry__lines__account")
        cash_lines = [
            l for l in (txn.payment.entry.lines or [])
            if l.account and l.account.id == self.outstanding_receipts_account.id
        ]
        self.assertTrue(cash_lines, "ACH-in-flight must post to the Outstanding Receipts (in-transit) account")
        bank_lines = [
            l for l in (txn.payment.entry.lines or [])
            if l.account and l.account.id == self.bank_account.id
        ]
        self.assertFalse(bank_lines, "ACH-in-flight must NOT post directly to Bank")

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertIn(invoice.payment_status, ["Paid", "Partially Paid"])

    async def test_method_reported_mid_flight_flags_ach(self):
        """When the payer picks ACH on the gateway's hosted page, the transaction was
        created as a normal (non-ACH) one; the reported us_bank_account method must flag
        it so funds still post to the in-transit account."""
        PaymentTransaction = get_model("PaymentTransaction")
        integration = await self.make_sandbox_ach_integration()

        invoice = await self.create_posted_invoice(amount=120.0)
        txn = await PaymentTransaction.create(
            integration=integration.id,
            financial_document=invoice.id,
            amount=120.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            state="Pending",
            # NOTE: is_ach NOT set — as when initiated via the card/Checkout path.
        )

        await txn.process_gateway_response(
            status="settling",
            gateway_reference="SANDBOX-ACHTXN-CHK",
            payment_method_type="us_bank_account",
        )

        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertTrue(txn.is_ach)
        self.assertEqual(txn.state, "Settling")
        await txn.fetch_related("payment", "payment__entry", "payment__entry__lines", "payment__entry__lines__account")
        cash_lines = [
            l for l in (txn.payment.entry.lines or [])
            if l.account and l.account.id == self.outstanding_receipts_account.id
        ]
        self.assertTrue(cash_lines, "ACH selected mid-flight must still post to the in-transit account")

    async def test_settlement_marks_settled_without_double_posting(self):
        """Settling → Captured records the settlement time and does NOT create a
        second Payment (idempotent)."""
        PaymentTransaction = get_model("PaymentTransaction")
        Payment = get_model("Payment")
        integration = await self.make_sandbox_ach_integration()

        invoice = await self.create_posted_invoice(amount=200.0)
        txn = await PaymentTransaction.create(
            integration=integration.id,
            financial_document=invoice.id,
            amount=200.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            is_ach=True,
            state="Pending",
        )

        await txn.process_gateway_response(status="settling", gateway_reference="SANDBOX-ACHTXN-2")
        txn = await PaymentTransaction.filter(id=txn.id).first()
        first_payment_id = txn.payment_id or (txn.payment and txn.payment.id)
        self.assertIsNotNone(first_payment_id)

        payments_before = await Payment.filter(id=first_payment_id).count()

        await txn.process_gateway_response(status="captured", gateway_reference="SANDBOX-ACHTXN-2")
        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(txn.state, "Captured")
        self.assertIsNotNone(txn.settled_at)
        # Same single Payment — no double post.
        self.assertEqual(txn.payment_id or (txn.payment and txn.payment.id), first_payment_id)
        self.assertEqual(await Payment.filter(id=first_payment_id).count(), payments_before)

    async def test_return_after_settlement_reverses_payment_and_reopens_invoice(self):
        """A bank return on a settled ACH debit reverses the Payment and re-opens the
        invoice — the late-reversal path cards never need."""
        PaymentTransaction = get_model("PaymentTransaction")
        FinancialDocument = get_model("FinancialDocument")
        integration = await self.make_sandbox_ach_integration()

        invoice = await self.create_posted_invoice(amount=300.0)
        txn = await PaymentTransaction.create(
            integration=integration.id,
            financial_document=invoice.id,
            amount=300.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            is_ach=True,
            state="Pending",
        )

        await txn.process_gateway_response(status="settling", gateway_reference="SANDBOX-ACHTXN-3")
        await txn.process_gateway_response(status="captured", gateway_reference="SANDBOX-ACHTXN-3")

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertIn(invoice.payment_status, ["Paid", "Partially Paid"])

        # Bank returns the debit days later (R01 NSF).
        await txn.process_gateway_response(
            status="returned",
            gateway_reference="SANDBOX-ACHTXN-3",
            return_code="R01",
            return_reason="Insufficient funds",
        )

        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(txn.state, "Returned")
        self.assertEqual(txn.return_code, "R01")

        # Linked Payment cancelled, invoice back to unpaid.
        await txn.fetch_related("payment")
        self.assertEqual(txn.payment.state, "Cancelled")
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertNotEqual(invoice.payment_status, "Paid")

    async def test_failure_before_settlement_also_reverses_the_recorded_payment(self):
        """A debit that fails BEFORE settling must reverse too — not just one returned
        after settling.

        The funds are recorded at Settling (optimistically, against the in-transit
        account, invoice reading paid), so any terminal-bad outcome has to un-record them.
        Only "returned" used to reverse: a plain "failed" left the Payment posted and the
        invoice paid for money that never arrived. Stripe's webhook happens to remap ACH
        failures to "returned", but a provider status lookup, another gateway or the
        reconciliation sweep can all report plain "failed" — so the invariant belongs in
        the backbone, and this pins it there.
        """
        PaymentTransaction = get_model("PaymentTransaction")
        FinancialDocument = get_model("FinancialDocument")
        integration = await self.make_sandbox_ach_integration()

        invoice = await self.create_posted_invoice(amount=400.0)
        txn = await PaymentTransaction.create(
            integration=integration.id,
            financial_document=invoice.id,
            amount=400.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            is_ach=True,
            state="Pending",
        )

        await txn.process_gateway_response(status="settling", gateway_reference="SANDBOX-ACHTXN-FAIL")
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertIn(invoice.payment_status, ["Paid", "Partially Paid"])

        # The bank rejects it before it ever settles, reported as a plain failure.
        await txn.process_gateway_response(
            status="failed",
            gateway_reference="SANDBOX-ACHTXN-FAIL",
            error_message="The bank declined the debit.",
        )

        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(txn.state, "Failed")
        await txn.fetch_related("payment")
        self.assertEqual(
            txn.payment.state,
            "Cancelled",
            "funds recorded at Settling must be un-recorded when the debit fails",
        )
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertNotEqual(invoice.payment_status, "Paid")

    async def test_card_failure_does_not_reverse_anything(self):
        """The reversal is scoped to funds that were actually recorded. A card that never
        reached Settling/Captured has no Payment to unwind, and a failure on it must not
        try to."""
        PaymentTransaction = get_model("PaymentTransaction")
        integration = await self.make_sandbox_ach_integration()

        invoice = await self.create_posted_invoice(amount=120.0)
        txn = await PaymentTransaction.create(
            integration=integration.id,
            financial_document=invoice.id,
            amount=120.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            state="Pending",
        )

        await txn.process_gateway_response(status="failed", error_message="Card declined.")

        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(txn.state, "Failed")
        self.assertIsNone(txn.payment_id or txn.payment)

    async def test_hard_return_revokes_mandate_soft_return_does_not(self):
        """A hard return (R02 account closed) revokes the saved mandate; a soft return
        (R01 NSF) leaves it Active for a retry."""
        PaymentTransaction = get_model("PaymentTransaction")
        PaymentToken = get_model("PaymentToken")

        # Hard return → revoked.
        token, integration = await self.make_ach_token()
        txn = await PaymentTransaction.create(
            integration=integration.id,
            payment_token=token.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            is_ach=True,
            state="Settling",
        )
        await txn.process_gateway_response(status="returned", return_code="R02", return_reason="Account closed")
        token = await PaymentToken.filter(id=token.id).first()
        self.assertEqual(token.state, "Revoked")

        # Soft return → still active.
        token2, integration2 = await self.make_ach_token()
        txn2 = await PaymentTransaction.create(
            integration=integration2.id,
            payment_token=token2.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            is_ach=True,
            state="Settling",
        )
        await txn2.process_gateway_response(status="returned", return_code="R01", return_reason="NSF")
        token2 = await PaymentToken.filter(id=token2.id).first()
        self.assertEqual(token2.state, "Active")


class TestACHUnmappedStatus(ACHTestBase):
    async def test_unmapped_status_leaves_state_untouched(self):
        """A status the backbone doesn't map (e.g. a provider returning 'unhandled'
        for a card chargeback) must NOT change the transaction state."""
        PaymentTransaction = get_model("PaymentTransaction")
        integration = await self.make_sandbox_ach_integration()
        txn = await PaymentTransaction.create(
            integration=integration.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            state="Captured",
        )
        await txn.process_gateway_response(status="unhandled", raw_response={"event": "charge.dispute.created"})
        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(txn.state, "Captured")


class TestACHMandateCharge(ACHTestBase):
    async def test_verified_mandate_charge_goes_to_settling(self):
        """Charging a verified bank mandate submits an ACH debit (→ Settling), not an
        instant capture."""
        token, integration = await self.make_ach_token(verification_status="Verified")

        txn = await token.charge(amount=150.0, currency=self.usd)
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertTrue(txn.is_ach)
        self.assertEqual(txn.state, "Settling")
        self.assertEqual(txn.payment_method_type, "ach")

    async def test_unverified_mandate_cannot_be_charged(self):
        """A mandate still pending micro-deposit verification refuses to charge."""
        token, integration = await self.make_ach_token(verification_status="Pending Verification")
        with self.assertRaises(UserError):
            await token.charge(amount=150.0, currency=self.usd)

    async def test_revoked_mandate_cannot_be_charged(self):
        token, integration = await self.make_ach_token(state="Revoked")
        with self.assertRaises(UserError):
            await token.charge(amount=150.0, currency=self.usd)


class TestACHMandateSetupFlow(ACHTestBase):
    async def test_apply_mandate_then_submit(self):
        """The hosted-flow model methods: confirm a mandate onto a transaction, then
        submit the debit off-session."""
        PaymentTransaction = get_model("PaymentTransaction")
        integration = await self.make_sandbox_ach_integration()

        invoice = await self.create_posted_invoice(amount=175.0)
        txn = await PaymentTransaction.create(
            integration=integration.id,
            financial_document=invoice.id,
            amount=175.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            state="Pending",
        )

        mandate = await integration.confirm_ach_mandate(txn, {"mode": "instant"})
        token = await txn.apply_ach_mandate(mandate)
        self.assertIsNotNone(token)
        self.assertEqual(token.verification_status, "Verified")

        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertTrue(txn.is_ach)

        await txn.submit_ach()
        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(txn.state, "Settling")
        self.assertIsNotNone(txn.payment_id or txn.payment)

    async def test_micro_deposit_mandate_is_pending_until_verified(self):
        """A micro-deposit mandate lands Pending Verification and only verifies with
        the correct amounts."""
        PaymentTransaction = get_model("PaymentTransaction")
        integration = await self.make_sandbox_ach_integration()

        txn = await PaymentTransaction.create(
            integration=integration.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            state="Pending",
        )

        mandate = await integration.confirm_ach_mandate(txn, {"mode": "micro_deposits"})
        token = await txn.apply_ach_mandate(mandate)
        self.assertEqual(token.verification_status, "Pending Verification")

        # Wrong amounts fail.
        result = await integration.verify_ach_micro_deposits(token, [10, 10])
        self.assertFalse(result["verified"])

        # Correct sandbox amounts (0.32 / 0.45) verify.
        result = await integration.verify_ach_micro_deposits(token, [32, 45])
        self.assertTrue(result["verified"])


class TestRevokePaymentMethod(ACHTestBase):
    """Revoking a saved method is a button, not a status picked from a dropdown on the form."""

    async def test_revoke_retires_an_active_method_once(self):
        token, _integration = await self.make_ach_token()
        Token = get_model("PaymentToken")
        await Token.action_revoke([token])
        token = await Token.filter(id=token.id).first()
        self.assertEqual(token.state, "Revoked")
        with self.assertRaises(UserError):
            await Token.action_revoke([token])
