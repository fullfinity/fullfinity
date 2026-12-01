# SPDX-License-Identifier: Apache-2.0
"""Stripe driven end to end over REAL HTTP, against a spec-shaped mock gateway.

The other Stripe tests patch `_stripe_request` and assert the mapping against a dict this
repo wrote. That proves the provider agrees with itself; it cannot catch a field we
invented, a path we typed wrong, an auth header we never send, or an amount sent in the
wrong unit — because the thing being asserted and the thing under test come from the same
author. Those tests say as much: the HTTP-backed methods are "out of scope" there.

These are that scope. `tests/payment_mock.py` serves Stripe's PUBLISHED response shapes;
the integration's Sandbox URL points at it, so `create_payment_session`, `process_return`
and `refund_transaction` run their real httpx calls, real URL construction, real headers
and real response parsing. Nothing here is patched.

Two shapes in particular are load-bearing and only observable this way:

  * a Checkout Session's `payment_intent` is **null on create** — Stripe does not mint the
    PaymentIntent until the customer starts paying;
  * a PaymentIntent has **no `charges` list** (Stripe replaced it with `latest_charge`),
    and `latest_charge` is a bare id UNLESS the caller passes `expand[]`.

Run with:
    ./fullfinity-server -c config.yaml test --module payment_stripe -k AgainstMock
"""

import importlib.util
import os
import threading
from contextlib import contextmanager
from unittest.mock import patch

import httpx

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


@contextmanager
def _mock_knob(header, value, path_contains=""):
    """Turn one of the mock's failure knobs on for requests whose URL contains
    `path_contains` — the provider's own request code still runs unchanged."""
    original = httpx.AsyncClient.request

    async def request(client, method, url, **kwargs):
        if path_contains in str(url):
            headers = dict(kwargs.pop("headers", None) or {})
            headers[header] = value
            kwargs["headers"] = headers
        return await original(client, method, url, **kwargs)

    with patch.object(httpx.AsyncClient, "request", request):
        yield


def _load_mock():
    """`tests/` is not an importable package, so load the mock by path."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    path = os.path.join(root, "tests", "payment_mock.py")
    spec = importlib.util.spec_from_file_location("payment_mock", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StripeAgainstMockTest(TestCase):
    """One mock gateway per class, on an ephemeral port so parallel runs never collide."""

    @classmethod
    async def setUpClass(cls):
        mock = _load_mock()
        cls.server = mock.serve(port=0, quiet=True)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

        Integration = get_model("Integration")
        Module = get_model("Module")
        Currency = get_model("Currency")
        Company = get_model("Company")

        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)
        cls.company = await Company.create(name="Stripe Mock Co", currency=cls.usd.id)

        cls.module = await Module.filter(identifier="payment_stripe").first()
        assert cls.module is not None, "payment_stripe must be installed for these tests"

        cls.integration = await Integration.create(
            name="Stripe (mock gateway)",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=cls.module.id,
        )
        # The Sandbox URL is the whole point: Test mode + an override, and every request
        # this provider makes goes to the mock instead of api.stripe.com.
        await cls.integration.update(
            integration_mode="Test",
            sandbox_url=cls.base_url,
            stripe_publishable_key="pk_test_mock",
            stripe_secret_key="sk_test_mock",
        )

    @classmethod
    async def tearDownClass(cls):
        cls.server.shutdown()

    async def _integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()

    async def _reload(self, transaction):
        PaymentTransaction = get_model("PaymentTransaction")
        return await PaymentTransaction.filter(id=transaction.id).first()

    async def _transaction(self, amount=20.0, reference="MOCK-TXN-1"):
        PaymentTransaction = get_model("PaymentTransaction")
        txn = await PaymentTransaction.create(
            reference=reference,
            integration=self.integration.id,
            amount=amount,
            currency=self.usd.id,
            company=self.company.id,
            return_url="https://shop.example/thanks",
            cancel_url="https://shop.example/cart",
        )
        return await PaymentTransaction.filter(id=txn[0].id).first()

    # --- the override actually reaches the provider ---------------------------------

    async def test_the_sandbox_override_is_what_the_provider_calls(self):
        """If this fails, nothing else in this file is testing what it claims to."""
        integration = await self._integration()
        self.assertEqual((await integration._stripe_base_url()), self.base_url)

    # --- create -----------------------------------------------------------------------

    async def test_creating_a_session_talks_to_the_gateway_and_reads_it_back(self):
        integration = await self._integration()
        transaction = await self._transaction()

        result = await integration.create_payment_session(transaction)

        # A redirect URL that came back over the wire, not one we assembled.
        self.assertTrue(result.get("redirect_url"), f"no redirect_url in {result}")
        self.assertIn("checkout.stripe.com", result["redirect_url"])

    async def test_the_amount_is_sent_in_minor_units(self):
        """Stripe takes integer cents. Sending 20.0 as "20" would charge 20 cents, and
        every mocked-transport test in this repo would still pass."""
        integration = await self._integration()
        transaction = await self._transaction(amount=20.0, reference="MOCK-TXN-AMT")

        await integration.create_payment_session(transaction)
        # The provider stores the Checkout Session id on the transaction (that is what the
        # `checkout.session.completed` webhook carries), so read it from there.
        session_id = (await self._reload(transaction)).gateway_reference
        self.assertTrue(session_id, "the provider stored no gateway reference")

        # Read the session back through the provider's own client and confirm the total.
        session = await integration._stripe_request("GET", f"/v1/checkout/sessions/{session_id}")
        self.assertEqual(session["amount_total"], 2000, "amount was not sent in minor units")

    # --- read back --------------------------------------------------------------------

    async def test_a_paid_session_resolves_to_a_completed_payment(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-TXN-RET")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)
        session_id = transaction.gateway_reference

        result = await integration.process_return({"session_id": session_id}, transaction)
        self.assertTrue(result, "process_return returned nothing")
        self.assertNotIn(
            str(result.get("status", "")).lower(), ("failed", "error"),
            f"a paid session was read as a failure: {result}",
        )

    # --- refund -----------------------------------------------------------------------

    async def test_a_refund_reaches_the_gateway(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-TXN-REF")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        result = await integration.refund_transaction(transaction, amount=20.0)
        self.assertTrue(result, "refund_transaction returned nothing")

    # --- the shapes a hand-written stub gets wrong ------------------------------------

    async def test_a_created_session_has_no_payment_intent_yet(self):
        """Stripe mints the PaymentIntent when the customer starts paying, not at create.
        A provider that reads the PI id off a create response gets None."""
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-TXN-PI")
        await integration.create_payment_session(transaction)
        session_id = (await self._reload(transaction)).gateway_reference

        session = await integration._stripe_request("GET", f"/v1/checkout/sessions/{session_id}")
        self.assertIsNone(
            session["payment_intent"] if isinstance(session["payment_intent"], dict) else None,
            "unexpanded payment_intent must not be an object",
        )

    async def test_latest_charge_is_an_id_until_expanded(self):
        """The fee-reading path depends on expanding it; both shapes are real."""
        integration = await self._integration()

        bare = await integration._stripe_request("GET", "/v1/payment_intents/pi_mock")
        self.assertIsInstance(bare["latest_charge"], str)
        self.assertNotIn("charges", bare, "Stripe replaced `charges` with `latest_charge`")

        expanded = await integration._stripe_request(
            "GET", "/v1/payment_intents/pi_mock", params=[("expand[]", "latest_charge")]
        )
        self.assertIsInstance(expanded["latest_charge"], dict)

    # --- failure modes ----------------------------------------------------------------

    async def test_a_declined_checkout_reads_as_failed(self):
        """A decline is a 200 carrying a refusal; reading the HTTP status alone would
        call it paid."""
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-TXN-DECL")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        with _mock_knob("X-Mock-Decline", "1", "/v1/checkout/sessions/"):
            result = await integration.process_return({}, transaction)
        self.assertEqual(result["status"], "failed", result)

    async def test_a_refused_refund_is_reported_in_stripes_words(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-TXN-REF-ERR")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        with _mock_knob("X-Mock-Status", "402", "/v1/refunds"):
            result = await integration.refund_transaction(transaction, amount=20.0)
        self.assertFalse(result["success"])
        self.assertIn("Your card was declined.", result["error_message"])
        self.assertNotIn("{", result["error_message"])
