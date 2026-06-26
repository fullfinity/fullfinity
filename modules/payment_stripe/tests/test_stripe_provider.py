"""
Tests for the Stripe payment provider (StripeIntegration).

These focus on the network-free, security-critical surface of the gateway:
webhook signature verification (HMAC-SHA256), webhook event -> transaction
status mapping, return-URL building, credential validation, and client config.
The HTTP-backed methods (create_payment_session, refund_transaction,
process_return with a session_id) call the Stripe API and are out of scope here.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module payment_stripe
"""

import hashlib
import hmac
import time
from unittest.mock import patch

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


WEBHOOK_SECRET = "whsec_test_secret"


class StripeProviderTestBase(TestCase):
    """Shared fixtures: a Stripe-backed Integration with credentials set."""

    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        Company = get_model("Company")
        Currency = get_model("Currency")

        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.company = await Company.create(name="Stripe Test Co", currency=cls.usd.id)

        cls.module = await Module.filter(identifier="payment_stripe").first()
        assert cls.module is not None, "payment_stripe module must be installed for these tests"

        cls.integration = await Integration.create(
            name="Stripe Test Gateway",
            integration_category="Online Payment",
            company=cls.company.id,
            module=cls.module.id,
        )
        await cls.integration.update(
            stripe_publishable_key="pk_test_123",
            stripe_secret_key="sk_test_123",
            stripe_webhook_secret=WEBHOOK_SECRET,
        )

    async def get_integration(self):
        """Reload the integration with its module relation prefetched."""
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()

    @staticmethod
    def sign(payload: bytes, secret: str = WEBHOOK_SECRET, timestamp: int = None) -> str:
        """Build a valid Stripe-style signature header for a payload."""
        if timestamp is None:
            timestamp = int(time.time())
        signed_payload = f"{timestamp}.".encode() + payload
        sig = hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest()
        return f"t={timestamp},v1={sig}"


class TestStripeWebhookSignature(StripeProviderTestBase):
    """verify_webhook_signature — the gateway's authentication boundary."""

    async def test_valid_signature_accepted(self):
        integration = await self.get_integration()
        payload = b'{"id":"evt_1","type":"payment_intent.succeeded"}'
        header = self.sign(payload)
        result = await integration.verify_webhook_signature(payload, header)
        self.assertTrue(result)

    async def test_wrong_secret_rejected(self):
        integration = await self.get_integration()
        payload = b'{"id":"evt_1"}'
        header = self.sign(payload, secret="whsec_attacker")
        result = await integration.verify_webhook_signature(payload, header)
        self.assertFalse(result)

    async def test_tampered_payload_rejected(self):
        integration = await self.get_integration()
        header = self.sign(b'{"amount":100}')
        # Sign the real amount but deliver a tampered body.
        result = await integration.verify_webhook_signature(b'{"amount":999999}', header)
        self.assertFalse(result)

    async def test_old_timestamp_rejected(self):
        integration = await self.get_integration()
        payload = b'{"id":"evt_1"}'
        # Outside the 5-minute tolerance window.
        header = self.sign(payload, timestamp=int(time.time()) - 600)
        result = await integration.verify_webhook_signature(payload, header)
        self.assertFalse(result)

    async def test_malformed_header_rejected(self):
        integration = await self.get_integration()
        result = await integration.verify_webhook_signature(b"{}", "not-a-valid-header")
        self.assertFalse(result)

    async def test_missing_webhook_secret_rejected(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Stripe No Secret",
            integration_category="Online Payment",
            company=self.company.id,
            module=self.module.id,
        )
        integration = await Integration.filter(id=integration.id).prefetch_related("module").first()
        payload = b'{"id":"evt_1"}'
        header = self.sign(payload)
        result = await integration.verify_webhook_signature(payload, header)
        self.assertFalse(result)


class TestStripeProcessWebhook(StripeProviderTestBase):
    """process_webhook — maps Stripe events to internal transaction status."""

    async def test_event_status_mapping(self):
        integration = await self.get_integration()
        cases = {
            "payment_intent.succeeded": "captured",
            "payment_intent.payment_failed": "failed",
            "payment_intent.canceled": "cancelled",
            "payment_intent.processing": "pending",
            "checkout.session.completed": "captured",
            "checkout.session.expired": "cancelled",
            "charge.refunded": "refunded",
        }
        for event_type, expected in cases.items():
            payload = {"data": {"object": {"id": "pi_1"}}}
            result = await integration.process_webhook(event_type, payload)
            self.assertEqual(result["status"], expected, msg=f"event {event_type}")

    async def test_unknown_event_defaults_pending(self):
        integration = await self.get_integration()
        result = await integration.process_webhook("some.unknown.event", {"data": {"object": {}}})
        self.assertEqual(result["status"], "pending")

    async def test_card_details_extracted(self):
        integration = await self.get_integration()
        payload = {
            "data": {
                "object": {
                    "id": "pi_1",
                    "payment_method_details": {
                        "type": "card",
                        "card": {"brand": "visa", "last4": "4242", "exp_month": 12, "exp_year": 2030},
                    },
                }
            }
        }
        result = await integration.process_webhook("payment_intent.succeeded", payload)
        self.assertEqual(result["payment_method_type"], "card")
        self.assertEqual(result["payment_method_details"]["last4"], "4242")
        self.assertEqual(result["payment_method_details"]["brand"], "visa")

    async def test_failed_event_extracts_error_message(self):
        integration = await self.get_integration()
        payload = {"data": {"object": {"id": "pi_1", "last_payment_error": {"message": "Card declined"}}}}
        result = await integration.process_webhook("payment_intent.payment_failed", payload)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_message"], "Card declined")


class TestStripeMisc(StripeProviderTestBase):
    """Credential validation, return-URL building, client config, return handling."""

    async def test_enable_requires_keys(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Stripe Unconfigured",
            integration_category="Online Payment",
            company=self.company.id,
            module=self.module.id,
        )
        integration = await Integration.filter(id=integration.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await integration.enable_integration()

    async def test_get_client_config(self):
        integration = await self.get_integration()
        config = await integration.get_client_config()
        self.assertEqual(config["publishable_key"], "pk_test_123")
        self.assertIn("js_url", config)

    async def test_process_return_without_session_is_pending(self):
        integration = await self.get_integration()
        result = await integration.process_return({})
        self.assertEqual(result["status"], "pending")

    async def test_build_return_url_appends_txn(self):
        integration = await self.get_integration()

        class _Txn:
            reference = "TXN-001"
            return_url = "https://shop.example/return"
            cancel_url = "https://shop.example/cancel?x=1"

        txn = _Txn()
        success = integration._stripe_build_return_url(txn, "success")
        self.assertIn("txn=TXN-001", success)
        self.assertIn("session_id={CHECKOUT_SESSION_ID}", success)

        # Cancel URL already has a query string -> uses '&' separator.
        cancel = integration._stripe_build_return_url(txn, "cancel")
        self.assertIn("&txn=TXN-001", cancel)


class TestStripeTerminal(StripeProviderTestBase):
    """Card-present capture via Stripe Terminal (server-driven). The Stripe HTTP layer
    is mocked; the first PaymentIntent GET already reports succeeded so the poll loop
    returns without sleeping."""

    async def _txn(self, amount=40.0):
        PaymentTransaction = get_model("PaymentTransaction")
        return await PaymentTransaction.create(
            integration=self.integration.id, amount=amount, currency=self.usd.id,
            company=self.company.id, state="Pending",
        )

    async def test_terminal_collect_captures_with_brand_last4(self):
        integration = await self.get_integration()
        txn = await self._txn(45.0)

        async def fake(self, method, path, **kwargs):
            if path == "/v1/payment_intents" and method == "POST":
                return {"id": "pi_t", "status": "requires_confirmation"}
            if path.endswith("/process_payment_intent"):
                return {"id": "pi_t", "status": "processing"}
            if path.startswith("/v1/payment_intents/"):
                return {
                    "id": "pi_t", "status": "succeeded",
                    "latest_charge": {"payment_method_details": {"card_present": {"brand": "visa", "last4": "4242"}}},
                }
            return {}

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            res = await integration.terminal_collect(txn, "tmr_x", 40.0, tip=5.0)

        self.assertEqual(res["status"], "captured")
        self.assertEqual(res["payment_method_details"]["last4"], "4242")
        self.assertEqual(res["payment_method_details"]["brand"], "visa")
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(txn.gateway_reference, "pi_t")

    async def test_terminal_collect_declined(self):
        integration = await self.get_integration()
        txn = await self._txn(20.0)

        async def fake(self, method, path, **kwargs):
            if path == "/v1/payment_intents" and method == "POST":
                return {"id": "pi_d", "status": "requires_confirmation"}
            if path.endswith("/process_payment_intent"):
                return {}
            if path.startswith("/v1/payment_intents/"):
                return {"id": "pi_d", "status": "requires_payment_method", "last_payment_error": {"message": "Declined."}}
            return {}

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            res = await integration.terminal_collect(txn, "tmr_x", 20.0)
        self.assertEqual(res["status"], "failed")
        self.assertIn("Declined", res["error_message"])
