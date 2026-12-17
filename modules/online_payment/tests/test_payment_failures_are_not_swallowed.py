# SPDX-License-Identifier: Apache-2.0
"""A failure while RECORDING a payment the gateway confirmed is never reported as success,
never turns a confirmed payment into a failed one, and never leaves half a payment behind.

Each of these used to be swallowed:
  * the gateway webhook answered 200 on a processing failure, so the gateway never retried —
    money it captured was never booked;
  * the return page overwrote a confirmed capture with Failed when anything after it raised —
    the customer, whose money was taken, was told the payment failed;
  * a paid order whose confirmation raised stayed a Quote with only a log line (that case is
    test_online_payment.TestPaymentTransaction.test_a_paid_order_that_cannot_be_confirmed_…).

Run with:
    ./fullfinity-server -c config.yaml test --module online_payment -k test_payment_failures
"""

import json
from unittest.mock import patch

from fullfinity.engine.base import get_model

from fullfinity.modules.online_payment.tests.test_online_payment import OnlinePaymentTestBase


class _WebhookRequest:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode()
        self.headers = {}

    async def body(self):
        return self._body


class _ReturnRequest:
    def __init__(self, transaction):
        # The return endpoint acts only for a browser carrying the attempt's secret.
        self.query_params = {"txn": transaction.reference, "checkout_token": transaction.checkout_token}


class _Failing:
    """Raises on the first `times` calls, then calls through to the real method."""

    def __init__(self, real, times=1):
        self.real, self.times = real, times

    def __call__(self, *args, **kwargs):
        if self.times > 0:
            self.times -= 1

            async def boom():
                raise RuntimeError("the books were locked for a moment")

            return boom()
        return self.real(*args, **kwargs)


class TestPaymentFailuresAreNotSwallowed(OnlinePaymentTestBase):
    # (The paid-order-not-confirmed case lives in test_online_payment.TestPaymentTransaction,
    # which already installs `sales` — installing it from a second class mid-run breaks the
    # classes set up after it in a scoped `--module online_payment` run.)

    async def _pending_txn(self, gateway_reference):
        invoice = await self.create_posted_invoice(amount=250.0)
        txn = await get_model("PaymentTransaction").create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=250.0, currency=self.usd.id, company=self.company.id,
            contact=self.customer.id, state="Pending", gateway_reference=gateway_reference,
        )
        return txn[0]

    async def test_a_webhook_whose_processing_fails_answers_5xx_and_leaves_nothing_behind(self):
        from fullfinity.modules.online_payment.routes.webhook import PaymentWebhookController

        txn = await self._pending_txn("gw_webhook_retry")
        Integration = get_model("Integration")
        Txn = get_model("PaymentTransaction")

        async def signed(self, payload, signature, headers=None):
            return True

        async def captured(self, event_type, payload):
            return {"status": "captured", "transaction_reference": "gw_webhook_retry"}

        controller = PaymentWebhookController()
        request = _WebhookRequest({"type": "payment.captured"})
        failing = _Failing(Txn._create_payment_record)
        with patch.object(Integration, "verify_webhook_signature", signed), \
                patch.object(Integration, "process_webhook", captured), \
                patch.object(Txn, "_create_payment_record", lambda self: failing(self)):
            first = await controller.handle_webhook(request, self.integration_enabled.id)
            self.assertEqual(first.status_code, 500, "a failed capture was acknowledged — no retry")
            after_failure = await Txn.filter(id=txn.id).first()
            self.assertEqual(after_failure.state, "Pending",
                             "the failed attempt left the transaction Captured with no Payment")

            # The gateway retries: now it books.
            second = await controller.handle_webhook(request, self.integration_enabled.id)
        self.assertEqual(second.status_code, 200)
        booked = await Txn.filter(id=txn.id).first()
        self.assertEqual(booked.state, "Captured")
        self.assertTrue(booked.payment_id, "the retry did not book the Payment")

    async def test_a_return_whose_recording_fails_never_reports_a_confirmed_capture_as_failed(self):
        from fullfinity.modules.online_payment.routes.payment import OnlinePaymentController

        txn = await self._pending_txn("gw_return_ok")
        Integration = get_model("Integration")
        Txn = get_model("PaymentTransaction")

        async def confirmed(self, params, transaction):
            return {"status": "captured", "gateway_reference": "gw_return_ok",
                    "amount": 250.0, "currency": "USD", "gateway_object": "gw_return_ok"}

        async def boom(self):
            raise RuntimeError("the books were locked for a moment")

        with patch.object(Integration, "process_return", confirmed), \
                patch.object(Txn, "_create_payment_record", boom):
            response = await OnlinePaymentController().payment_return(_ReturnRequest(txn))
        after = await Txn.filter(id=txn.id).first()
        self.assertNotEqual(after.state, "Failed", "a capture the gateway confirmed was marked Failed")
        body = response.body.decode()
        self.assertNotIn("Failed", body)
        self.assertIn("Pending", body)

    async def test_a_cancellation_read_on_the_return_is_recorded(self):
        """The customer gave up on their bank's check, came back, and the return read the
        payment as cancelled — but recorded nothing, leaving it to the webhook; when a late
        event from before the cancellation had arrived, nothing put it right (#453)."""
        from fullfinity.modules.online_payment.routes.payment import OnlinePaymentController

        txn = await self._pending_txn("gw_abandoned")
        Integration = get_model("Integration")
        Txn = get_model("PaymentTransaction")

        async def cancelled(self, params, transaction):
            return {"status": "cancelled", "gateway_reference": "gw_abandoned",
                    "error_message": "The payment was cancelled."}

        with patch.object(Integration, "process_return", cancelled):
            response = await OnlinePaymentController().payment_return(_ReturnRequest(txn))
        self.assertEqual((await Txn.filter(id=txn.id).first()).state, "Cancelled")
        body = response.body.decode()
        self.assertIn("Cancelled", body)
        self.assertNotIn("Successful", body)


class TestUnverifiableWebhookIsRefused(OnlinePaymentTestBase):
    """The webhook route is unauthenticated and runs elevated, so an integration that cannot
    verify an event must refuse it. The base used to answer True — any provider without its
    own check (a new gateway, a hand-made record) booked an unsigned POST as a capture."""

    async def test_an_integration_without_verification_refuses_an_unsigned_capture(self):
        from fullfinity.modules.online_payment.routes.webhook import PaymentWebhookController

        Integration = get_model("Integration")
        Txn = get_model("PaymentTransaction")
        invoice = await self.create_posted_invoice(amount=99.0)
        txn = (await Txn.create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=99.0, currency=self.usd.id, company=self.company.id,
            contact=self.customer.id, state="Pending", gateway_reference="gw_forged",
        ))[0]

        async def captured(self, event_type, payload):
            return {"status": "captured", "transaction_reference": "gw_forged"}

        self.assertFalse(await self.integration_enabled.verify_webhook_signature(b"{}", ""))
        request = _WebhookRequest({"type": "payment.captured"})
        with patch.object(Integration, "process_webhook", captured):
            response = await PaymentWebhookController().handle_webhook(
                request, self.integration_enabled.id)
        self.assertEqual(response.status_code, 401)
        self.assertEqual((await Txn.filter(id=txn.id).first()).state, "Pending")

    async def test_the_company_whose_secret_verifies_owns_the_event(self):
        """Gateway secrets are per company and a webhook arrives with no company in force, so
        a plain read saw only the company-less slot and refused every company's genuine event.
        Each company with the integration enabled is tried; the one that verifies is the
        company the event is processed under."""
        from fullfinity.engine.base import as_company, env_ctx
        from fullfinity.modules.online_payment.routes.webhook import PaymentWebhookController

        Integration = get_model("Integration")
        other = (await get_model("Company").create(name="Webhook Second Co", currency=self.usd.id))[0]
        integration = (await Integration.create(
            name="Per-company gateway", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments")))[0]
        with as_company(other.id):
            await integration.update(enabled=True)

        seen = {}

        async def only_b_verifies(self, payload, signature, headers=None):
            return env_ctx.get().company_id == other.id

        async def record(self, event_type, payload):
            seen["company"] = env_ctx.get().company_id
            return {"status": "unhandled"}

        with patch.object(Integration, "verify_webhook_signature", only_b_verifies), \
                patch.object(Integration, "process_webhook", record):
            response = await PaymentWebhookController().handle_webhook(
                _WebhookRequest({"type": "x"}), integration.id)
        self.assertNotEqual(response.status_code, 401)
        self.assertEqual(seen.get("company"), other.id)


class TestALateEventCannotUndoACapture(OnlinePaymentTestBase):
    """Gateways deliver out of order: a `pending`/`authorized` event that arrives after the
    capture must not move a booked payment back — only forward, to a refund or a return."""

    async def test_a_stale_pending_after_capture_changes_nothing(self):
        Txn = get_model("PaymentTransaction")
        invoice = await self.create_posted_invoice(amount=40.0)
        txn = (await Txn.create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=40.0, currency=self.usd.id, company=self.company.id,
            contact=self.customer.id, state="Pending", gateway_reference="gw_late",
        ))[0]
        await txn.process_gateway_response(status="captured", gateway_reference="gw_late")
        txn = await Txn.filter(id=txn.id).first()
        self.assertEqual(txn.state, "Captured")
        for stale in ("pending", "authorized", "failed", "cancelled"):
            await txn.process_gateway_response(status=stale, gateway_reference="gw_late")
            txn = await Txn.filter(id=txn.id).first()
            self.assertEqual(txn.state, "Captured", stale)
        await txn.process_gateway_response(status="refunded", gateway_reference="gw_late")
        self.assertEqual((await Txn.filter(id=txn.id).first()).state, "Refunded")

    async def test_a_late_event_after_a_decline_leaves_it_declined(self):
        """Stripe sent `payment_intent.created` after `payment_intent.payment_failed`: the
        declined renewal charge went back to Pending and read as possibly paid (#417)."""
        Txn = get_model("PaymentTransaction")
        invoice = await self.create_posted_invoice(amount=40.0)
        txn = (await Txn.create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=40.0, currency=self.usd.id, company=self.company.id, is_off_session=True,
            contact=self.customer.id, state="Pending", gateway_reference="pi_declined",
        ))[0]
        await txn.process_gateway_response(status="failed", gateway_reference="pi_declined",
                                           error_message="Your card was declined.")
        await txn.process_gateway_response(status="pending", gateway_reference="pi_declined",
                                           gateway_status="payment_intent.created")
        txn = await Txn.filter(id=txn.id).first()
        self.assertEqual((txn.state, txn.error_message), ("Failed", "Your card was declined."))
        # A later success still lands: a second card in the same checkout.
        await txn.process_gateway_response(status="captured", gateway_reference="pi_declined")
        self.assertEqual((await Txn.filter(id=txn.id).first()).state, "Captured")

    async def test_a_late_event_after_a_cancellation_leaves_it_cancelled(self):
        """Stripe sent `payment_intent.created` 0.2 s after `payment_intent.canceled`: an
        abandoned card check went back to Pending, and the customer was told their card could
        not be saved instead of that nothing was charged (#453)."""
        Txn = get_model("PaymentTransaction")
        invoice = await self.create_posted_invoice(amount=40.0)
        txn = (await Txn.create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=40.0, currency=self.usd.id, company=self.company.id,
            contact=self.customer.id, state="Pending", gateway_reference="pi_abandoned",
        ))[0]
        await txn.process_gateway_response(status="cancelled", gateway_reference="pi_abandoned")
        await txn.process_gateway_response(status="pending", gateway_reference="pi_abandoned",
                                           gateway_status="payment_intent.created")
        self.assertEqual((await Txn.filter(id=txn.id).first()).state, "Cancelled")
        # A real later outcome still lands: a second card in the same checkout.
        await txn.process_gateway_response(status="captured", gateway_reference="pi_abandoned")
        self.assertEqual((await Txn.filter(id=txn.id).first()).state, "Captured")
