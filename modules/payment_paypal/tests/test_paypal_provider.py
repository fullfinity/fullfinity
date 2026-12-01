# SPDX-License-Identifier: Apache-2.0
"""
Tests for the PayPal payment provider (PayPalIntegration).

PayPal verifies webhooks via a server-side API call, so signature
verification can only be exercised here for its network-free guard clauses
(missing webhook id / missing headers). The webhook event -> status mapping,
credential validation, return handling, and client config are pure logic and
fully covered. HTTP-backed methods (create_payment_session, capture, refund)
are out of scope here.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module payment_paypal
"""

from unittest.mock import patch

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class PayPalProviderTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        Company = get_model("Company")
        Currency = get_model("Currency")

        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.company = await Company.create(name="PayPal Test Co", currency=cls.usd.id)

        cls.module = await Module.filter(identifier="payment_paypal").first()
        assert cls.module is not None, "payment_paypal module must be installed for these tests"

        cls.integration = await Integration.create(
            name="PayPal Test Gateway",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=cls.module.id,
        )
        await cls.integration.update(
            paypal_client_id="paypal_client",
            paypal_client_secret="paypal_secret",
            paypal_webhook_id="WH-123",
        )

    async def get_integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestPayPalWebhookSignatureGuards(PayPalProviderTestBase):
    """Only the network-free guard clauses are exercised here."""

    async def test_missing_webhook_id_rejected(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="PayPal No Webhook",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=self.module.id,
        )
        integration = await Integration.filter(id=integration.id).prefetch_related("module").first()
        result = await integration.verify_webhook_signature(b"{}", "", headers={"x": "y"})
        self.assertFalse(result)

    async def test_missing_headers_rejected(self):
        integration = await self.get_integration()
        result = await integration.verify_webhook_signature(b"{}", "", headers=None)
        self.assertFalse(result)


class TestPayPalProcessWebhook(PayPalProviderTestBase):
    async def test_event_status_mapping(self):
        integration = await self.get_integration()
        cases = {
            "PAYMENT.CAPTURE.COMPLETED": "captured",
            "PAYMENT.CAPTURE.PENDING": "pending",
            "PAYMENT.CAPTURE.DENIED": "failed",
            "PAYMENT.CAPTURE.REFUNDED": "refunded",
            "PAYMENT.CAPTURE.REVERSED": "refunded",
            "CHECKOUT.ORDER.COMPLETED": "captured",
            "CHECKOUT.ORDER.APPROVED": "pending",
        }
        for event_type, expected in cases.items():
            payload = {"resource": {"id": "cap_1"}}
            result = await integration.process_webhook(event_type, payload)
            self.assertEqual(result["status"], expected, msg=f"event {event_type}")

    async def test_unknown_event_defaults_pending(self):
        integration = await self.get_integration()
        result = await integration.process_webhook("SOME.OTHER.EVENT", {"resource": {}})
        self.assertEqual(result["status"], "pending")

    async def test_reference_prefers_order_id(self):
        integration = await self.get_integration()
        payload = {
            "resource": {
                "id": "cap_1",
                "supplementary_data": {"related_ids": {"order_id": "ORDER-9"}},
            }
        }
        result = await integration.process_webhook("PAYMENT.CAPTURE.COMPLETED", payload)
        self.assertEqual(result["transaction_reference"], "ORDER-9")
        self.assertEqual(result["payment_method_type"], "paypal")

    async def test_payer_details_extracted(self):
        integration = await self.get_integration()
        payload = {
            "payer": {"email_address": "buyer@example.com", "payer_id": "PID9"},
            "resource": {"id": "cap_1"},
        }
        result = await integration.process_webhook("PAYMENT.CAPTURE.COMPLETED", payload)
        self.assertEqual(result["payment_method_details"]["payer_email"], "buyer@example.com")
        self.assertEqual(result["payment_method_details"]["capture_id"], "cap_1")


class TestPayPalMisc(PayPalProviderTestBase):
    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="PayPal Unconfigured",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=self.module.id,
        )
        integration = await Integration.filter(id=integration.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await integration.enable_integration()

    async def test_get_client_config_empty(self):
        integration = await self.get_integration()
        config = await integration.get_client_config()
        self.assertEqual(config, {})

    async def test_process_return_without_token_is_pending(self):
        integration = await self.get_integration()
        result = await integration.process_return({})
        self.assertEqual(result["status"], "pending")


class TestPayPalReturnCapturesTheStoredOrder(PayPalProviderTestBase):
    """The return captures the order THIS attempt created — never the `token` in the URL."""

    async def test_a_replayed_order_token_is_not_captured(self):
        PaymentTransaction = get_model("PaymentTransaction")
        txn = (await PaymentTransaction.create(
            integration=self.integration.id, amount=5000.0, currency=self.usd.id,
            company=self.company.id, state="Pending", gateway_reference="ORDER-OURS",
        ))[0]
        integration = await self.get_integration()
        captured = []

        async def fake(self, method, path, **kwargs):
            captured.append(path)
            order_id = path.split("/")[-2]
            return {
                "id": order_id, "status": "COMPLETED",
                "purchase_units": [{
                    "reference_id": txn.reference,
                    "payments": {"captures": [{
                        "id": "CAP1", "status": "COMPLETED",
                        "amount": {"currency_code": "USD", "value": "5000.00"},
                    }]},
                }],
            }

        with patch.object(get_model("Integration"), "_paypal_request", fake):
            result = await integration.process_return({"token": "ORDER-ATTACKER"}, txn)

        self.assertEqual(captured, ["/v2/checkout/orders/ORDER-OURS/capture"])
        self.assertEqual(result["status"], "captured")
        self.assertEqual(result["amount"], 5000.0)

    async def test_a_captured_amount_short_of_the_attempt_is_refused(self):
        PaymentTransaction = get_model("PaymentTransaction")
        txn = (await PaymentTransaction.create(
            integration=self.integration.id, amount=5000.0, currency=self.usd.id,
            company=self.company.id, state="Pending", gateway_reference="ORDER-SHORT",
        ))[0]
        integration = await self.get_integration()

        async def fake(self, method, path, **kwargs):
            return {
                "id": "ORDER-SHORT", "status": "COMPLETED",
                "purchase_units": [{"reference_id": txn.reference, "payments": {"captures": [{
                    "id": "CAP2", "status": "COMPLETED",
                    "amount": {"currency_code": "USD", "value": "1.00"}}]}}],
            }

        with patch.object(get_model("Integration"), "_paypal_request", fake):
            result = await integration.resolve_return({}, txn)
        self.assertEqual(result["status"], "unverified")
