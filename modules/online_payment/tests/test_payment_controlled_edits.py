# SPDX-License-Identifier: Apache-2.0
"""The answered-payment and closed-link freezes (`PaymentTransaction._controlled_edits`,
`PaymentLink._controlled_edits`).

Run as the real roles — the harness's ambient elevate() lifts every freeze. A payment
the gateway has answered keeps its terms (amount, customer, document); its outcome keeps
moving through paths that are not all elevated — the Refund button, a late capture of an
attempt that had failed — and those must still land. A paid or cancelled link keeps what
the customer was sent, while its open stamp and use counter still move.

Run with:
    ./fullfinity-server -c config.yaml test --module online_payment -k test_payment_controlled_edits
"""
from unittest import mock

from fullfinity.engine.base import UserError, get_model

# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.modules.online_payment.tests.test_online_payment import OnlinePaymentTestBase


class TestPaymentControlledEdits(OnlinePaymentTestBase):
    async def setUp(self):
        await super().setUp()
        # Each role works in the company that raised the invoices, as in production. Payment
        # transactions are written by the payments admin; links by a billing user.
        for group in ("invoicing_user", "online_payment_admin"):
            user = await self.role_user(group)
            await user.update(
                allowed_companies=[["link", [self.company.id]]], default_company=self.company.id,
            )

    async def _transaction(self, state, **vals):
        PaymentTransaction = get_model("PaymentTransaction")
        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            amount=100.0,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            state=state,
            **vals,
        )
        return await PaymentTransaction.filter(id=txn.id).first()

    async def test_a_captured_payment_refuses_a_new_amount(self):
        txn = await self._transaction("Captured")
        with self.assertRaises(UserError) as caught:
            async with self.act_as_role("online_payment_admin"):
                await txn.update(amount=1.0)
        self.assertIn("already been processed", str(caught.exception))

    async def test_refund_still_records_on_a_captured_payment(self):
        txn = await self._transaction("Captured", gateway_reference="gw_refund_1")
        Integration = get_model("Integration")

        async def refunds(self, transaction, amount):
            return {"success": True, "refund_reference": "re_1"}

        with mock.patch.object(Integration, "refund_transaction", refunds):
            async with self.act_as_role("online_payment_admin"):
                await txn.action_refund()

        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(txn.state, "Refunded")
        self.assertTrue(any(entry.get("type") == "refund" for entry in txn.webhook_log or []))

    async def test_a_late_capture_still_lands_on_a_failed_attempt(self):
        """Gateways deliver out of order: a capture can arrive after the attempt was marked
        Failed. Its outcome fields move in the same write as the state."""
        invoice = await self.create_posted_invoice(amount=100.0)
        txn = await self._transaction("Failed", financial_document=invoice.id)

        async with self.act_as_role("online_payment_admin"):
            await txn.process_gateway_response(
                status="captured",
                gateway_reference="gw_late_1",
                gateway_status="succeeded",
                raw_response={"id": "gw_late_1"},
            )

        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(txn.state, "Captured")
        self.assertEqual(txn.gateway_reference, "gw_late_1")
        self.assertIsNotNone(txn.payment_id, "the capture booked its payment")

    async def test_a_used_link_keeps_its_terms_but_still_counts(self):
        PaymentLink = get_model("PaymentLink")
        link = await PaymentLink.create(
            amount=100.0, currency=self.usd.id, company=self.company.id, max_uses=1,
        )
        await link.mark_used()
        link = await PaymentLink.filter(id=link.id).first()
        self.assertEqual(link.state, "Used")

        with self.assertRaises(UserError) as caught:
            async with self.act_as_role("invoicing_user"):
                await link.update(amount=5.0)
        self.assertIn("This payment link is closed", str(caught.exception))

        async with self.act_as_role("invoicing_user"):
            await link.mark_accessed()
            await link.mark_used()
            await link.action_regenerate()
        link = await PaymentLink.filter(id=link.id).first()
        self.assertEqual(link.use_count, 2)
        self.assertIsNotNone(link.last_accessed_at)

    async def test_an_expired_link_can_still_be_extended(self):
        """Expired is not closed: Extend moves the expiry and reactivates it in one write."""
        from datetime import timedelta

        from fullfinity.engine.utils import utc_now

        PaymentLink = get_model("PaymentLink")
        link = await PaymentLink.create(
            amount=100.0, currency=self.usd.id, company=self.company.id,
            expires_at=utc_now() - timedelta(days=1),
        )
        link = await PaymentLink.filter(id=link.id).first()
        await link.is_valid()
        link = await PaymentLink.filter(id=link.id).first()
        self.assertEqual(link.state, "Expired")

        async with self.act_as_role("invoicing_user"):
            await link.action_extend(days=7)
        link = await PaymentLink.filter(id=link.id).first()
        self.assertEqual(link.state, "Active")
