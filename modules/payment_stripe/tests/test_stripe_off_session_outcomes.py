# SPDX-License-Identifier: Apache-2.0
"""What an off-session charge's failure MEANS, and how later events find their transaction.

  * a timeout or a 5xx used to be a decline: the retry charged again under a new key, and the
    first charge's success arrived as an event that matched nothing and was dropped;
  * a refused API key (401/403) was a decline too, so every renewal dunned the customer for a
    setup problem of ours;
  * a Checkout payment confirmed by the webhook kept its session id, while its refunds and
    disputes name the PaymentIntent — they matched nothing.

Run with:
    ./fullfinity-server -c config.yaml test --module payment_stripe -k test_stripe_off_session
"""
import uuid
from unittest.mock import patch

import httpx

from fullfinity.engine.base import ConfigurationError, get_model

# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.modules.payment_stripe.tests.test_stripe_provider import StripeProviderTestBase


def _answer(status, body=None, exc=None):
    async def request(client, method, url, **kwargs):
        if exc is not None:
            raise exc
        return httpx.Response(status, json=body or {}, request=httpx.Request(method, str(url)))
    return request


class TestStripeOffSessionOutcomes(StripeProviderTestBase):
    async def _charge_parts(self):
        Contact = get_model("Contact")
        customer = (await Contact.create(name="Off-session Customer", is_customer=True))[0]
        token = (await get_model("PaymentToken").create(
            token_reference=f"pm_{uuid.uuid4().hex[:10]}", integration=self.integration.id,
            contact=customer.id, company=self.company.id, payment_method_type="card",
        ))[0]
        txn = (await get_model("PaymentTransaction").create(
            integration=self.integration.id, amount=25.0, currency=self.usd.id,
            company=self.company.id, contact=customer.id, is_off_session=True, state="Pending",
            idempotency_key=f"key-{uuid.uuid4().hex[:6]}",
        ))[0]
        return token, txn

    async def test_a_timeout_is_unknown_not_declined(self):
        integration = await self.get_integration()
        token, txn = await self._charge_parts()
        with patch.object(httpx.AsyncClient, "request",
                          _answer(0, exc=httpx.ReadTimeout("slow"))):
            result = await integration.charge_saved_token(txn, token, 25.0)
        self.assertEqual(result["status"], "pending")

    async def test_a_server_error_is_unknown_not_declined(self):
        integration = await self.get_integration()
        token, txn = await self._charge_parts()
        with patch.object(httpx.AsyncClient, "request",
                          _answer(500, {"error": {"message": "Something went wrong"}})):
            result = await integration.charge_saved_token(txn, token, 25.0)
        self.assertEqual(result["status"], "pending")

    async def test_a_card_decline_is_still_a_decline(self):
        integration = await self.get_integration()
        token, txn = await self._charge_parts()
        body = {"error": {"type": "card_error", "code": "card_declined", "message": "Declined"}}
        with patch.object(httpx.AsyncClient, "request", _answer(402, body)):
            result = await integration.charge_saved_token(txn, token, 25.0)
        self.assertEqual(result["status"], "failed")

    async def test_a_refused_key_is_a_setup_problem(self):
        integration = await self.get_integration()
        token, txn = await self._charge_parts()
        body = {"error": {"type": "invalid_request_error", "message": "Invalid API Key provided"}}
        with patch.object(httpx.AsyncClient, "request", _answer(401, body)):
            with self.assertRaises(ConfigurationError):
                await integration.charge_saved_token(txn, token, 25.0)

    async def test_an_unanswered_charge_is_found_by_our_reference(self):
        """The sweep looks the intent up by the reference in its metadata."""
        integration = await self.get_integration()
        _, txn = await self._charge_parts()
        found = {"data": [{"id": "pi_found", "status": "succeeded", "amount": 2500,
                           "currency": "usd", "metadata": {"transaction_ref": txn.reference}}]}
        with patch.object(httpx.AsyncClient, "request", _answer(200, found)):
            result = await integration.fetch_transaction_status(txn)
        self.assertEqual(result["status"], "captured")
        self.assertEqual(result["gateway_reference"], "pi_found")

        with patch.object(httpx.AsyncClient, "request", _answer(200, {"data": []})):
            result = await integration.fetch_transaction_status(txn)
        self.assertEqual(result["status"], "failed", "never reached Stripe: nothing was taken")

    async def test_a_paid_session_is_rebound_to_its_intent(self):
        integration = await self.get_integration()
        payload = {"data": {"object": {
            "id": "cs_paid", "object": "checkout.session", "payment_status": "paid",
            "payment_intent": "pi_after", "metadata": {"transaction_ref": "TX-REBIND"},
        }}}
        result = await integration.process_webhook("checkout.session.completed", payload)
        self.assertEqual(result["gateway_reference"], "pi_after")
        self.assertEqual(result["merchant_reference"], "TX-REBIND")

    async def test_a_checkout_intent_carries_our_reference(self):
        """Without it the intent's own events (and a timed-out lookup) cannot find us."""
        from fullfinity.modules.payment_stripe.tests.test_stripe_provider import _Wire

        integration = await self.get_integration()
        txn = (await get_model("PaymentTransaction").create(
            reference="STRIPE-META-1", integration=self.integration.id, amount=10.0,
            currency=self.usd.id, company=self.company.id,
            return_url="https://shop.example/thanks", cancel_url="https://shop.example/cart",
        ))[0]
        with _Wire({"id": "cs_meta", "url": "https://checkout.stripe.com/c/pay/m"}) as wire:
            await integration.create_payment_session(txn)
        sent = wire.calls[0]["data"]
        self.assertEqual(sent.get("payment_intent_data[metadata][transaction_ref]"), "STRIPE-META-1")


class TestStripeDisputeReports(StripeProviderTestBase):
    """A card dispute is reported as it moves, not booked as a refund when it opens."""

    async def _report(self, event_type, **dispute):
        integration = await self.get_integration()
        obj = {"id": "dp_1", "payment_intent": "pi_1", "amount": 4000, "currency": "usd",
               "payment_method_details": {"type": "card"}, **dispute}
        return await integration.process_webhook(event_type, {"data": {"object": obj}})

    async def test_an_opened_dispute_holds_the_money(self):
        result = await self._report(
            "charge.dispute.created", status="needs_response",
            balance_transactions=[{"amount": -4000, "fee": 1500, "currency": "usd"}])
        self.assertEqual(result["dispute"], {
            "reference": "dp_1", "amount": 40.0, "fee": 15.0, "fee_currency": "USD", "status": "Open"})
        self.assertIsNone(result["refunds"], "a dispute is not a refund")

    async def test_an_inquiry_books_nothing(self):
        result = await self._report("charge.dispute.created", status="warning_needs_response")
        self.assertIsNone(result["dispute"])

    async def test_outcomes(self):
        self.assertEqual((await self._report("charge.dispute.closed", status="won"))["dispute"]["status"], "Won")
        self.assertEqual((await self._report("charge.dispute.closed", status="lost"))["dispute"]["status"], "Lost")
        self.assertEqual(
            (await self._report("charge.dispute.funds_reinstated", status="won"))["dispute"]["status"], "Won")
