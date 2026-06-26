"""
Tests for the Razorpay payment provider (RazorpayIntegration).

Covers the network-free surface: webhook signature verification
(HMAC-SHA256 hexdigest over the raw body), webhook event -> status mapping,
credential validation, and client config. HTTP-backed methods
(create_payment_session, refund_transaction) are out of scope here.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module payment_razorpay
"""

import hashlib
import hmac
from unittest.mock import patch

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


WEBHOOK_SECRET = "rzp_webhook_secret"


class RazorpayProviderTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        Company = get_model("Company")
        Currency = get_model("Currency")

        cls.inr = await Currency.filter(name="INR").first()
        if not cls.inr:
            cls.inr = await Currency.create(name="INR", symbol="₹", rounding=0.01, active=True)

        cls.company = await Company.create(name="Razorpay Test Co", currency=cls.inr.id)

        cls.module = await Module.filter(identifier="payment_razorpay").first()
        assert cls.module is not None, "payment_razorpay module must be installed for these tests"

        cls.integration = await Integration.create(
            name="Razorpay Test Gateway",
            integration_category="Online Payment",
            company=cls.company.id,
            module=cls.module.id,
        )
        await cls.integration.update(
            razorpay_key_id="rzp_test_key",
            razorpay_key_secret="rzp_test_secret",
            razorpay_webhook_secret=WEBHOOK_SECRET,
        )

    async def get_integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()

    @staticmethod
    def sign(payload: bytes, secret: str = WEBHOOK_SECRET) -> str:
        return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


class TestRazorpayWebhookSignature(RazorpayProviderTestBase):
    async def test_valid_signature_accepted(self):
        integration = await self.get_integration()
        payload = b'{"event":"payment.captured"}'
        result = await integration.verify_webhook_signature(payload, self.sign(payload))
        self.assertTrue(result)

    async def test_wrong_secret_rejected(self):
        integration = await self.get_integration()
        payload = b'{"event":"payment.captured"}'
        result = await integration.verify_webhook_signature(payload, self.sign(payload, "attacker"))
        self.assertFalse(result)

    async def test_tampered_payload_rejected(self):
        integration = await self.get_integration()
        sig = self.sign(b'{"amount":100}')
        result = await integration.verify_webhook_signature(b'{"amount":999}', sig)
        self.assertFalse(result)

    async def test_missing_webhook_secret_rejected(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Razorpay No Secret",
            integration_category="Online Payment",
            company=self.company.id,
            module=self.module.id,
        )
        integration = await Integration.filter(id=integration.id).prefetch_related("module").first()
        payload = b"{}"
        result = await integration.verify_webhook_signature(payload, self.sign(payload))
        self.assertFalse(result)


class TestRazorpayProcessWebhook(RazorpayProviderTestBase):
    async def test_event_status_mapping(self):
        integration = await self.get_integration()
        cases = {
            "payment.authorized": "authorized",
            "payment.captured": "captured",
            "payment.failed": "failed",
            "order.paid": "captured",
            "refund.processed": "refunded",
            "refund.created": "refunded",
        }
        for event_type, expected in cases.items():
            payload = {"payload": {"payment": {"entity": {"id": "pay_1"}}}}
            result = await integration.process_webhook(event_type, payload)
            self.assertEqual(result["status"], expected, msg=f"event {event_type}")

    async def test_unknown_event_defaults_pending(self):
        integration = await self.get_integration()
        result = await integration.process_webhook("unknown.event", {"payload": {}})
        self.assertEqual(result["status"], "pending")

    async def test_card_details_extracted(self):
        integration = await self.get_integration()
        payload = {
            "payload": {
                "payment": {
                    "entity": {
                        "id": "pay_1",
                        "method": "card",
                        "card": {"network": "Visa", "last4": "1111"},
                    }
                }
            }
        }
        result = await integration.process_webhook("payment.captured", payload)
        self.assertEqual(result["payment_method_type"], "card")
        self.assertEqual(result["payment_method_details"]["last4"], "1111")

    async def test_upi_details_extracted(self):
        integration = await self.get_integration()
        payload = {"payload": {"payment": {"entity": {"id": "pay_1", "method": "upi", "vpa": "user@bank"}}}}
        result = await integration.process_webhook("payment.captured", payload)
        self.assertEqual(result["payment_method_details"]["vpa"], "user@bank")

    async def test_failed_event_extracts_error_message(self):
        integration = await self.get_integration()
        payload = {"payload": {"payment": {"entity": {"id": "pay_1", "error_description": "Insufficient funds"}}}}
        result = await integration.process_webhook("payment.failed", payload)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_message"], "Insufficient funds")


class TestRazorpayMisc(RazorpayProviderTestBase):
    async def test_enable_requires_keys(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Razorpay Unconfigured",
            integration_category="Online Payment",
            company=self.company.id,
            module=self.module.id,
        )
        integration = await Integration.filter(id=integration.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await integration.enable_integration()

    async def test_get_client_config_empty(self):
        integration = await self.get_integration()
        config = await integration.get_client_config()
        self.assertEqual(config, {})


class TestRazorpayQr(RazorpayProviderTestBase):
    """Dynamic UPI QR for the POS / account-to-account path."""

    async def test_qr_credited_maps_to_captured_with_qr_id(self):
        integration = await self.get_integration()
        payload = {
            "event": "qr_code.credited",
            "payload": {
                "qr_code": {"entity": {"id": "qr_test123"}},
                "payment": {"entity": {"id": "pay_abc", "method": "upi", "vpa": "user@bank"}},
            },
        }
        result = await integration.process_webhook("qr_code.credited", payload)
        self.assertEqual(result["status"], "captured")
        # Matches the stored gateway_reference (the QR id), not the payment id.
        self.assertEqual(result["transaction_reference"], "qr_test123")
        self.assertEqual(result["payment_method_type"], "upi")
        self.assertEqual(result["payment_method_details"]["payment_id"], "pay_abc")
        self.assertEqual(result["payment_method_details"]["vpa"], "user@bank")

    async def test_create_qr_session_returns_image_and_stores_qr_id(self):
        integration = await self.get_integration()
        PaymentTransaction = get_model("PaymentTransaction")
        txn = await PaymentTransaction.create(
            integration=integration.id, amount=250.0, currency=self.inr.id, company=self.company.id, state="Pending",
        )

        async def fake_req(self, method, path, **kwargs):
            assert path == "/v1/payments/qr_codes", path
            return {"id": "qr_made", "image_url": "https://img/qr.png", "status": "active"}

        with patch.object(get_model("Integration"), "_razorpay_request", fake_req):
            res = await integration.create_payment_session(txn, "QR Code")

        self.assertEqual(res["integration_type"], "QR Code")
        self.assertEqual(res["qr_image_url"], "https://img/qr.png")
        txn = await PaymentTransaction.filter(id=txn.id).first()
        self.assertEqual(txn.gateway_reference, "qr_made")
