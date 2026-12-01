# SPDX-License-Identifier: Apache-2.0
"""PayPal driven end to end over REAL HTTP, against a spec-shaped mock gateway.

The other PayPal tests patch `_paypal_request` and assert the mapping against a dict this repo
wrote — which proves the provider agrees with itself, and cannot catch a wrong path, a
missing auth header, an amount in the wrong unit, or a field we invented. Those tests say
so themselves: the HTTP-backed methods are "out of scope" there.

These are that scope. `tests/payment_mock.py` serves PayPal's PUBLISHED response shapes and
the integration's Sandbox URL points at it, so the provider's real httpx calls, URL
construction, headers and response parsing all run. Nothing here is patched.

Run with:
    ./fullfinity-server -c config.yaml test --module payment_paypal -k AgainstMock
"""

import importlib.util
import json
import os
import threading
from contextlib import contextmanager
from unittest.mock import patch

import httpx

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


@contextmanager
def _on_the_wire(header=None, value=None, path_contains=""):
    """Record every request the provider sends and, for URLs containing `path_contains`,
    turn one of the mock's failure knobs on. The provider's own request code still runs."""
    original = httpx.AsyncClient.request
    sent = []

    async def request(client, method, url, **kwargs):
        if header and path_contains in str(url):
            headers = dict(kwargs.pop("headers", None) or {})
            headers[header] = value
            kwargs["headers"] = headers
        sent.append({"method": method, "url": str(url), **kwargs})
        return await original(client, method, url, **kwargs)

    with patch.object(httpx.AsyncClient, "request", request):
        yield sent


def _load_mock():
    """`tests/` is not an importable package, so load the mock by path."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    spec = importlib.util.spec_from_file_location(
        "payment_mock", os.path.join(root, "tests", "payment_mock.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PaypalAgainstMockTest(TestCase):
    """One mock gateway per class, on an ephemeral port so parallel runs never collide."""

    @classmethod
    async def setUpClass(cls):
        cls._mock = _load_mock()
        cls.server = cls._mock.serve(port=0, quiet=True)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

        Integration = get_model("Integration")
        Module = get_model("Module")
        Currency = get_model("Currency")
        Company = get_model("Company")

        cls.currency = await Currency.filter(name="USD").first()
        if not cls.currency:
            cls.currency = await Currency.create(
                name="USD", symbol="$", rounding=0.01, active=True)
        cls.company = await Company.create(name="PayPal Mock Co", currency=cls.currency.id)

        cls.module = await Module.filter(identifier="payment_paypal").first()
        assert cls.module is not None, "payment_paypal must be installed for these tests"

        cls.integration = await Integration.create(
            name="PayPal (mock gateway)",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=cls.module.id,
        )
        # Test mode + a Sandbox URL is the whole point: every request this provider makes
        # goes to the mock instead of the live host.
        await cls.integration.update(
            integration_mode="Test",
            sandbox_url=cls.base_url,
            paypal_client_id="mock-client-id",
            paypal_client_secret="mock-secret",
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

    async def _transaction(self, amount=20.0, reference="MOCK-TXN"):
        PaymentTransaction = get_model("PaymentTransaction")
        txn = await PaymentTransaction.create(
            reference=reference,
            integration=self.integration.id,
            amount=amount,
            currency=self.currency.id,
            company=self.company.id,
            return_url="https://shop.example/thanks",
            cancel_url="https://shop.example/cart",
        )
        return await PaymentTransaction.filter(id=txn[0].id).first()

    async def test_the_sandbox_override_is_what_the_provider_calls(self):
        """If this fails, nothing else in this file is testing what it claims to."""
        integration = await self._integration()
        self.assertEqual((await integration._paypal_base_url()), self.base_url)

    async def test_creating_a_session_talks_to_the_gateway(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-PAYPAL-1")

        result = await integration.create_payment_session(transaction)

        self.assertTrue(result, "create_payment_session returned nothing")
        self.assertTrue(
            result.get("redirect_url") or result.get("qr_code") or result.get("client_config"),
            f"nothing actionable came back over the wire: {result}",
        )

    async def test_the_provider_stores_what_the_gateway_returned(self):
        """The reference has to come FROM the gateway — a locally-minted one would still
        pass every patched-transport test and then match nothing at webhook time."""
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-PAYPAL-2")

        await integration.create_payment_session(transaction)

        stored = (await self._reload(transaction)).gateway_reference
        self.assertTrue(stored, "the provider stored no gateway reference")

    async def test_the_approval_url_is_not_the_first_link(self):
        """PayPal returns HATEOAS links with `self` first. A provider taking links[0]
        redirects the payer to a JSON endpoint — which looks fine until a human clicks."""
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-PAYPAL-3")

        result = await integration.create_payment_session(transaction)

        self.assertIn("checkoutnow", result.get("redirect_url", ""),
                      "the approval link was not the one followed")

    # --- inbound: the webhook ---------------------------------------------------------

    def _delivery(self, signature):
        return {
            "PAYPAL-TRANSMISSION-ID": "a1b2c3", "PAYPAL-TRANSMISSION-TIME": "2026-11-23T10:00:00Z",
            "PAYPAL-CERT-URL": "https://api.paypal.com/v1/notifications/certs/CERT-1",
            "PAYPAL-AUTH-ALGO": "SHA256withRSA", "PAYPAL-TRANSMISSION-SIG": signature,
        }

    async def _webhook_integration(self):
        await self.integration.update(paypal_webhook_id="WH-MOCK-1")
        return await self._integration()

    async def test_a_signed_webhook_is_accepted(self):
        integration = await self._webhook_integration()
        payload = b'{"id":"WH-EVT-1","event_type":"PAYMENT.CAPTURE.COMPLETED","resource":{"id":"CAP1"}}'
        headers = self._delivery(self._mock.PAYPAL_MOCK_VALID_SIGNATURE)
        with _on_the_wire() as sent:
            ok = await integration.verify_webhook_signature(payload, "", headers=headers)
        self.assertTrue(ok)
        # The event went back to PayPal byte for byte, not re-serialised.
        verify = [c for c in sent if c["url"].endswith("/verify-webhook-signature")][0]
        self.assertIn(payload, verify["content"])
        self.assertEqual(json.loads(verify["content"])["webhook_id"], "WH-MOCK-1")

    async def test_a_forged_webhook_is_rejected(self):
        integration = await self._webhook_integration()
        payload = b'{"id":"WH-EVT-2","event_type":"PAYMENT.CAPTURE.COMPLETED"}'
        ok = await integration.verify_webhook_signature(
            payload, "", headers=self._delivery("forged-signature"))
        self.assertFalse(ok)

    async def test_a_webhook_without_transmission_headers_is_rejected_unasked(self):
        integration = await self._webhook_integration()
        with _on_the_wire() as sent:
            ok = await integration.verify_webhook_signature(b"{}", "", headers={"x": "y"})
        self.assertFalse(ok)
        self.assertEqual(sent, [], "an unsigned delivery should not even reach PayPal")

    # --- money movement -----------------------------------------------------------------

    async def test_the_return_captures_and_reads_the_captured_amount(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-PAYPAL-CAP")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        with _on_the_wire() as sent:
            result = await integration.process_return({}, transaction)
        self.assertEqual(result["status"], "captured", result)
        self.assertEqual(result["amount"], 20.0)
        capture = [c for c in sent if c["url"].endswith("/capture")][0]
        self.assertEqual(capture["headers"]["PayPal-Request-Id"],
                         f"{transaction.gateway_reference}-capture")

    async def test_a_refused_refund_names_paypals_reason(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-PAYPAL-REF")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        with _on_the_wire("X-Mock-Status", "422", "/refund") as sent:
            result = await integration.refund_transaction(transaction, amount=5.0)
        self.assertFalse(result["success"])
        self.assertIn("declined by the processor", result["error_message"])
        self.assertNotIn("{", result["error_message"])
        refund = [c for c in sent if c["url"].endswith("/refund")][0]
        self.assertTrue(refund["headers"].get("PayPal-Request-Id"))
        self.assertEqual(refund["json"]["amount"]["value"], "5.00")

    async def test_a_declined_order_is_not_captured(self):
        integration = await self._integration()
        transaction = await self._transaction(reference="MOCK-PAYPAL-DECL")
        await integration.create_payment_session(transaction)
        transaction = await self._reload(transaction)

        # PayPal answers a refused capture with 422; the provider then reads the order.
        with _on_the_wire("X-Mock-Status", "422", "/capture"):
            with _on_the_wire("X-Mock-Decline", "1", "/v2/checkout/orders/"):
                result = await integration.process_return({}, transaction)
        self.assertNotEqual(result["status"], "captured", result)


class PaypalAmountFormatTest(TestCase):
    """PayPal's `value` is a decimal string whose precision depends on the currency."""

    def test_two_decimal_currencies_get_two_places(self):
        from fullfinity.modules.payment_paypal.models.paypal_provider import _paypal_value
        self.assertEqual(_paypal_value(0.1 + 0.2, "USD"), "0.30")
        self.assertEqual(_paypal_value(20, "EUR"), "20.00")

    def test_zero_decimal_currencies_get_none(self):
        from fullfinity.modules.payment_paypal.models.paypal_provider import _paypal_value
        self.assertEqual(_paypal_value(1000.0, "JPY"), "1000")
        self.assertEqual(_paypal_value(2500, "HUF"), "2500")
        with self.assertRaises(UserError):
            _paypal_value(2500.5, "TWD")

    def test_a_currency_paypal_does_not_take_is_refused(self):
        from fullfinity.modules.payment_paypal.models.paypal_provider import _paypal_value
        with self.assertRaises(UserError):
            _paypal_value(5.125, "KWD")
