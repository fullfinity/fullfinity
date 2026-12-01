# SPDX-License-Identifier: Apache-2.0
"""
Tests for the Square payment provider (SquareIntegration).

Covers the network-free surface: webhook signature verification
(Base64-encoded HMAC-SHA256 over notification_url + raw body), webhook
event -> status mapping, credential validation, and client config.
HTTP-backed methods (create_payment_session, refund_transaction) are out
of scope here.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module payment_square
"""

from unittest.mock import patch
import base64
import hashlib
import hmac

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


SIGNATURE_KEY = "sq_webhook_sig_key"
WEBHOOK_URL = "https://shop.example/payment/webhook/1"


class SquareProviderTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        Company = get_model("Company")
        Currency = get_model("Currency")

        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.company = await Company.create(name="Square Test Co", currency=cls.usd.id)

        cls.module = await Module.filter(identifier="payment_square").first()
        assert cls.module is not None, "payment_square module must be installed for these tests"

        cls.integration = await Integration.create(
            name="Square Test Gateway",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=cls.module.id,
        )
        await cls.integration.update(
            square_access_token="sq_access_token",
            square_location_id="LOC123",
            square_webhook_signature_key=SIGNATURE_KEY,
            square_webhook_url=WEBHOOK_URL,
        )

    async def get_integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()

    @staticmethod
    def sign(payload: bytes, key: str = SIGNATURE_KEY, url: str = WEBHOOK_URL) -> str:
        message = url.encode() + payload
        digest = hmac.new(key.encode(), message, hashlib.sha256).digest()
        return base64.b64encode(digest).decode()


class TestSquareWebhookSignature(SquareProviderTestBase):
    async def test_valid_signature_in_header(self):
        integration = await self.get_integration()
        payload = b'{"type":"payment.updated"}'
        headers = {"x-square-hmacsha256-signature": self.sign(payload)}
        result = await integration.verify_webhook_signature(payload, "", headers=headers)
        self.assertTrue(result)

    async def test_valid_signature_in_arg_fallback(self):
        integration = await self.get_integration()
        payload = b'{"type":"payment.updated"}'
        # When no header is provided, the raw signature arg is used.
        result = await integration.verify_webhook_signature(payload, self.sign(payload))
        self.assertTrue(result)

    async def test_wrong_key_rejected(self):
        integration = await self.get_integration()
        payload = b'{"type":"payment.updated"}'
        headers = {"x-square-hmacsha256-signature": self.sign(payload, key="attacker")}
        result = await integration.verify_webhook_signature(payload, "", headers=headers)
        self.assertFalse(result)

    async def test_tampered_payload_rejected(self):
        integration = await self.get_integration()
        headers = {"x-square-hmacsha256-signature": self.sign(b'{"amount":1}')}
        result = await integration.verify_webhook_signature(b'{"amount":2}', "", headers=headers)
        self.assertFalse(result)

    async def test_missing_signature_rejected(self):
        integration = await self.get_integration()
        result = await integration.verify_webhook_signature(b"{}", "", headers={})
        self.assertFalse(result)

    async def test_missing_signature_key_rejected(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Square No Key",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=self.module.id,
        )
        integration = await Integration.filter(id=integration.id).prefetch_related("module").first()
        payload = b"{}"
        headers = {"x-square-hmacsha256-signature": self.sign(payload)}
        result = await integration.verify_webhook_signature(payload, "", headers=headers)
        self.assertFalse(result)


class TestSquareWebhookUrlDefaultsToOwnEndpoint(SquareProviderTestBase):
    """Square signs the notification URL with the body. Left blank, that URL is this
    integration's own webhook address — a delivery signed for another URL is refused."""

    async def _without_override(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Square Own URL", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), module=self.module.id)
        await integration.update(square_access_token="t", square_location_id="L",
                                 square_webhook_signature_key=SIGNATURE_KEY)
        return await Integration.filter(id=integration.id).prefetch_related("module").first()

    async def test_signed_for_its_own_address_is_accepted(self):
        integration = await self._without_override()
        payload = b'{"type":"payment.updated"}'
        signature = self.sign(payload, url=integration.payment_webhook_url)
        self.assertTrue(integration.payment_webhook_url)
        self.assertTrue(await integration.verify_webhook_signature(
            payload, "", headers={"x-square-hmacsha256-signature": signature}))

    async def test_signed_for_another_address_is_rejected(self):
        integration = await self._without_override()
        payload = b'{"type":"payment.updated"}'
        signature = self.sign(payload, url="https://attacker.example/hook")
        self.assertFalse(await integration.verify_webhook_signature(
            payload, "", headers={"x-square-hmacsha256-signature": signature}))


class TestSquareProcessWebhook(SquareProviderTestBase):
    async def test_payment_status_mapping(self):
        integration = await self.get_integration()
        cases = {
            "COMPLETED": "captured",
            "APPROVED": "authorized",
            "PENDING": "pending",
            "CANCELED": "cancelled",
            "FAILED": "failed",
        }
        for square_status, expected in cases.items():
            payload = {"data": {"object": {"payment": {"id": "pay_1", "status": square_status}}}}
            result = await integration.process_webhook("payment.updated", payload)
            self.assertEqual(result["status"], expected, msg=f"square status {square_status}")

    async def test_unknown_payment_status_defaults_pending(self):
        integration = await self.get_integration()
        payload = {"data": {"object": {"payment": {"id": "pay_1", "status": "WAT"}}}}
        result = await integration.process_webhook("payment.updated", payload)
        self.assertEqual(result["status"], "pending")

    async def test_card_details_extracted(self):
        integration = await self.get_integration()
        payload = {
            "data": {
                "object": {
                    "payment": {
                        "id": "pay_1",
                        "status": "COMPLETED",
                        "source_type": "CARD",
                        "card_details": {
                            "card": {"card_brand": "VISA", "last_4": "1111", "exp_month": 1, "exp_year": 2031}
                        },
                    }
                }
            }
        }
        result = await integration.process_webhook("payment.created", payload)
        self.assertEqual(result["status"], "captured")
        self.assertEqual(result["payment_method_details"]["last4"], "1111")


class TestSquareMisc(SquareProviderTestBase):
    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Square Unconfigured",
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


async def _fake_square_ok(self, method, path, **kwargs):
    """Simulate a successful Square Terminal Checkout (first poll already COMPLETED)."""
    if method == "POST" and path == "/v2/terminals/checkouts":
        return {"checkout": {"id": "co_1", "status": "PENDING"}}
    if path.startswith("/v2/terminals/checkouts/"):
        return {"checkout": {"status": "COMPLETED", "payment_ids": ["pay_1"]}}
    if path.startswith("/v2/payments/"):
        return {"payment": {"card_details": {"card": {"card_brand": "VISA", "last_4": "1111"}}}}
    return {}


class TestSquareTerminal(SquareProviderTestBase):
    """Card-present capture via Square Terminal Checkout (HTTP layer mocked)."""

    async def _txn(self, amount=30.0):
        PaymentTransaction = get_model("PaymentTransaction")
        return await PaymentTransaction.create(
            integration=self.integration.id, amount=amount, currency=self.usd.id,
            company=self.company.id, state="Pending",
        )

    async def test_terminal_collect_completes_with_brand_last4(self):
        integration = await self.get_integration()
        txn = await self._txn(35.0)
        with patch.object(get_model("Integration"), "_square_request", _fake_square_ok):
            res = await integration.terminal_collect(txn, "device_1", 30.0, tip=5.0)
        self.assertEqual(res["status"], "captured")
        self.assertEqual(res["payment_method_details"]["last4"], "1111")
        self.assertEqual(res["payment_method_details"]["brand"], "VISA")
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        self.assertEqual(txn.gateway_reference, "co_1")

    async def test_terminal_collect_cancelled(self):
        integration = await self.get_integration()
        txn = await self._txn(20.0)

        async def fake(self, method, path, **kwargs):
            if method == "POST" and path == "/v2/terminals/checkouts":
                return {"checkout": {"id": "co_2", "status": "PENDING"}}
            if path.startswith("/v2/terminals/checkouts/"):
                return {"checkout": {"status": "CANCELED", "cancel_reason": "BUYER_CANCELED"}}
            return {}

        with patch.object(get_model("Integration"), "_square_request", fake):
            res = await integration.terminal_collect(txn, "device_1", 20.0)
        self.assertEqual(res["status"], "failed")
        self.assertIn("BUYER_CANCELED", res["error_message"])

    async def test_supports_terminal(self):
        integration = await self.get_integration()
        self.assertTrue(await integration.supports_terminal())


class TestSquareReturnReadsTheStoredOrder(SquareProviderTestBase):
    """A `transactionId` on the return URL is only the browser's copy: a payment of ANOTHER
    order — someone's genuine $1 — must not be read as this attempt's."""

    async def _txn(self, order_id):
        PaymentTransaction = get_model("PaymentTransaction")
        return (await PaymentTransaction.create(
            integration=self.integration.id, amount=5000.0, currency=self.usd.id,
            company=self.company.id, state="Pending", gateway_reference=order_id,
        ))[0]

    async def test_a_payment_of_another_order_is_not_reported_captured(self):
        integration = await self.get_integration()
        txn = await self._txn("ORDER-OURS")

        async def fake(self, method, path, **kwargs):
            if path.startswith("/v2/payments/"):
                return {"payment": {"id": "PAY-OTHER", "status": "COMPLETED", "order_id": "ORDER-OTHER",
                                    "amount_money": {"amount": 100, "currency": "USD"}}}
            if path == "/v2/orders/ORDER-OURS":
                return {"order": {"id": "ORDER-OURS", "state": "OPEN",
                                  "total_money": {"amount": 500000, "currency": "USD"}}}
            raise AssertionError(f"unexpected read {path}")

        with patch.object(get_model("Integration"), "_square_request", fake):
            result = await integration.process_return(
                {"orderId": "ORDER-OTHER", "transactionId": "PAY-OTHER"}, txn
            )
        self.assertNotEqual(result["status"], "captured")
        self.assertEqual(result["gateway_reference"], "ORDER-OURS")

    async def test_this_orders_payment_is_reported_with_its_amount(self):
        integration = await self.get_integration()
        txn = await self._txn("ORDER-MINE")

        async def fake(self, method, path, **kwargs):
            return {"payment": {"id": "PAY-MINE", "status": "COMPLETED", "order_id": "ORDER-MINE",
                                "amount_money": {"amount": 500000, "currency": "USD"}}}

        with patch.object(get_model("Integration"), "_square_request", fake):
            result = await integration.resolve_return({"transactionId": "PAY-MINE"}, txn)
        self.assertEqual(result["status"], "captured")
        self.assertEqual(result["amount"], 5000.0)
