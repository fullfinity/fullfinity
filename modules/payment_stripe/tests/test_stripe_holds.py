# SPDX-License-Identifier: Apache-2.0
"""Stripe holds: a card authorised now and captured (or released) later.

Network-free: `_stripe_request` is replaced, so what is pinned is what we ASK Stripe for and how
we READ its answers — the session asks for a manual capture, a held session and intent read as
"authorized" (never as a bank debit in flight, which an "unpaid" completed session otherwise is),
the capture takes exactly the amount asked under a retry-safe key, and a hold Stripe has already
dropped reads as released rather than as a failure.

Run with:
    ./fullfinity-server -c config.yaml test --module payment_stripe -k test_stripe_holds
"""
from unittest.mock import patch

import httpx

from fullfinity.engine.base import epoch_seconds, get_model

from fullfinity.modules.payment_stripe.tests.test_stripe_provider import StripeProviderTestBase


class TestStripeHolds(StripeProviderTestBase):
    async def _hold(self, gateway_reference="cs_hold", amount=99.0, state="Authorized"):
        return (await get_model("PaymentTransaction").create(
            integration=self.integration.id, amount=amount, currency=self.usd.id,
            company=self.company.id, state=state, manual_capture=True,
            gateway_reference=gateway_reference, return_url="https://hub.test/r",
            cancel_url="https://hub.test/c"))[0]

    async def test_stripe_can_hold(self):
        self.assertTrue(await (await self.get_integration()).supports_manual_capture())

    async def test_the_checkout_session_asks_for_a_manual_capture_on_a_card(self):
        integration = await self.get_integration()
        txn = await self._hold(gateway_reference=None, state="Pending")
        sent = {}

        async def fake(self, method, path, **kwargs):
            sent.update(kwargs.get("data") or {})
            return {"id": "cs_new", "url": "https://checkout.stripe.test/cs_new"}

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            await integration.create_payment_session(txn, "Redirect")
        self.assertEqual(sent["payment_intent_data[capture_method]"], "manual")
        self.assertEqual(sent["metadata[capture]"], "manual")
        self.assertEqual(sent["allowed_payment_method_types[0]"], "card")
        self.assertNotIn("allowed_payment_method_types[1]", sent)

    async def test_a_completed_hold_session_is_authorized_not_a_debit_in_flight(self):
        integration = await self.get_integration()
        result = await integration.process_webhook("checkout.session.completed", {"data": {"object": {
            "id": "cs_hold", "payment_status": "unpaid", "metadata": {"capture": "manual"},
            "payment_method_types": ["card"]}}})
        self.assertEqual(result["status"], "authorized")
        self.assertNotEqual(result["payment_method_type"], "us_bank_account")

    async def test_an_intent_waiting_for_capture_reads_authorized_with_its_deadline(self):
        integration = await self.get_integration()
        mapped = integration._stripe_map_intent({
            "id": "pi_1", "status": "requires_capture", "payment_method_types": ["card"],
            "latest_charge": {"payment_method_details": {"card": {"capture_before": 1900000000}}}})
        self.assertEqual(mapped["status"], "authorized")
        self.assertEqual(epoch_seconds(mapped["authorized_until"]), 1900000000)

    async def test_capture_takes_the_amount_asked_under_a_retry_safe_key(self):
        integration = await self.get_integration()
        txn = await self._hold()
        calls = []

        async def fake(self, method, path, idempotency_key=None, **kwargs):
            calls.append((method, path, idempotency_key, kwargs.get("data")))
            if path == "/v1/checkout/sessions/cs_hold":
                return {"id": "cs_hold", "payment_intent": "pi_hold"}
            return {"id": "pi_hold", "status": "succeeded"}

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            result = await integration.capture_authorization(txn, 80.0)
        self.assertEqual(result["status"], "captured")
        method, path, key, data = calls[-1]
        self.assertEqual((method, path), ("POST", "/v1/payment_intents/pi_hold/capture"))
        self.assertEqual(data["amount_to_capture"], 8000)
        self.assertEqual(key, f"{txn.reference}-capture-8000")

    async def test_a_hold_stripe_already_dropped_reads_as_released(self):
        integration = await self.get_integration()
        txn = await self._hold(gateway_reference="pi_gone")
        request = httpx.Request("POST", "https://api.stripe.com/v1/payment_intents/pi_gone/capture")

        async def fake(self, method, path, **kwargs):
            if method == "POST":
                raise httpx.HTTPStatusError("unexpected state", request=request, response=httpx.Response(
                    400, request=request, json={"error": {"code": "payment_intent_unexpected_state"}}))
            return {"id": "pi_gone", "status": "canceled"}

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            captured = await integration.capture_authorization(txn, 99.0)
            released = await integration.void_authorization(txn)
        self.assertEqual(captured["status"], "cancelled")
        self.assertEqual(released["status"], "cancelled")

    async def test_void_cancels_the_intent(self):
        integration = await self.get_integration()
        txn = await self._hold(gateway_reference="pi_held")
        calls = []

        async def fake(self, method, path, idempotency_key=None, **kwargs):
            calls.append((method, path, idempotency_key))
            return {"id": "pi_held", "status": "canceled"}

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            result = await integration.void_authorization(txn)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(calls, [("POST", "/v1/payment_intents/pi_held/cancel", f"{txn.reference}-void")])


class TestStripeBillingDetails(StripeProviderTestBase):
    """What the card step asks Stripe's page for, and where the answer is read back from: the
    Stripe Customer, which keeps what Checkout collected and any later change."""

    async def test_a_hold_that_collects_billing_details_asks_for_the_address_and_tax_id(self):
        integration = await self.get_integration()
        txn = (await get_model("PaymentTransaction").create(
            integration=self.integration.id, amount=10.0, currency=self.usd.id,
            company=self.company.id, state="Pending", manual_capture=True,
            save_payment_method=True, collect_billing_details=True,
            return_url="https://hub.test/r", cancel_url="https://hub.test/c"))[0]
        sent = {}

        async def fake(self, method, path, **kwargs):
            sent.update(kwargs.get("data") or {})
            return {"id": "cs_new", "url": "https://checkout.stripe.test/cs_new"}

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            await integration.create_payment_session(txn, "Redirect")
        self.assertEqual(sent["billing_address_collection"], "required")
        self.assertEqual(sent["tax_id_collection[enabled]"], "true")

    async def test_a_setup_session_asks_for_the_address_only_when_told(self):
        integration = await self.get_integration()
        sent = []

        async def fake(self, method, path, **kwargs):
            sent.append(dict(kwargs.get("data") or {}))
            return {"id": "cs_setup", "url": "https://checkout.stripe.test/cs_setup"}

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            await integration.create_setup_session(None, self.company, "https://hub.test/r")
            await integration.create_setup_session(None, self.company, "https://hub.test/r",
                                                   collect_billing_details=True)
        self.assertNotIn("billing_address_collection", sent[0])
        self.assertEqual(sent[1]["billing_address_collection"], "required")

    async def test_details_are_read_from_the_customer_behind_a_session_or_an_intent(self):
        integration = await self.get_integration()
        calls = []

        async def fake(self, method, path, **kwargs):
            calls.append((path, kwargs.get("params")))
            if path == "/v1/checkout/sessions/cs_done":
                return {"id": "cs_done", "customer": "cus_1",
                        "customer_details": {"address": {"country": "FR"}}}
            if path == "/v1/payment_intents/pi_done":
                return {"id": "pi_done", "customer": "cus_1"}
            if path == "/v1/customers/cus_1":
                return {"id": "cus_1", "name": "Acme", "address": {
                    "line1": "1 Main St", "line2": None, "city": "Dublin", "state": None,
                    "postal_code": "D02", "country": "ie"},
                    "tax_ids": {"data": [{"type": "eu_vat", "value": "IE6388047V"}]}}
            raise AssertionError(path)

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            from_session = await integration.billing_details("cs_done")
            from_intent = await integration.billing_details("pi_done")
        for details in (from_session, from_intent):
            self.assertEqual(details["country"], "IE", "the customer's address, not the session's")
            self.assertEqual((details["line1"], details["city"], details["postal_code"]),
                             ("1 Main St", "Dublin", "D02"))
            self.assertEqual(details["tax_ids"],
                             [{"type": "eu_vat", "value": "IE6388047V", "verification": None}])
        self.assertIn(("/v1/customers/cus_1", {"expand[]": "tax_ids"}), calls)

    async def test_a_customer_holding_nothing_falls_back_to_what_the_page_collected(self):
        integration = await self.get_integration()

        async def fake(self, method, path, **kwargs):
            if path == "/v1/checkout/sessions/cs_done":
                return {"id": "cs_done", "customer": "cus_2", "customer_details": {
                    "name": "Bea", "address": {"country": "de", "postal_code": "10115"},
                    "tax_ids": []}}
            return {"id": "cus_2", "address": None, "tax_ids": {"data": []}}

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            details = await integration.billing_details("cs_done")
        self.assertEqual((details["country"], details["postal_code"]), ("DE", "10115"))


class TestTaxIdReadBack(StripeProviderTestBase):
    """`set_customer_tax_id`: a number the register refused is checked again when the customer
    gives it again, and READ BACK as refused otherwise — re-registering it on every read turned
    the refusal back into `pending` each time, so it was never seen."""

    async def _ask(self, recheck_failed):
        integration = await self.get_integration()
        calls = []

        async def fake(self, method, path, **kwargs):
            calls.append((method, path))
            if method == "GET" and path == "/v1/customers/cus_1/tax_ids":
                return {"data": [{"id": "txi_1", "type": "eu_vat", "value": "DE111111111",
                                  "verification": {"status": "unverified"}}]}
            if method == "DELETE":
                return {"deleted": True}
            if method == "POST" and path == "/v1/customers/cus_1/tax_ids":
                return {"id": "txi_2", "type": "eu_vat", "value": "DE111111111",
                        "verification": {"status": "pending"}}
            raise AssertionError((method, path))

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            answer = await integration.set_customer_tax_id(
                "cus_1", "eu_vat", "DE111111111", recheck_failed=recheck_failed)
        return answer, calls

    async def test_reading_back_a_refused_number_leaves_it_refused(self):
        answer, calls = await self._ask(recheck_failed=False)
        self.assertEqual(answer["verification"], "unverified")
        self.assertEqual(calls, [("GET", "/v1/customers/cus_1/tax_ids")])

    async def test_giving_a_refused_number_again_checks_it_again(self):
        answer, calls = await self._ask(recheck_failed=True)
        self.assertEqual(answer["verification"], "pending")
        self.assertIn(("DELETE", "/v1/customers/cus_1/tax_ids/txi_1"), calls)
        self.assertIn(("POST", "/v1/customers/cus_1/tax_ids"), calls)
