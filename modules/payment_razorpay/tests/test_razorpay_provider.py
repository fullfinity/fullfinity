# SPDX-License-Identifier: Apache-2.0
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

        cls.inr = await Currency.filter(name="INR").include_archived().first()
        if not cls.inr:
            cls.inr = await Currency.create(name="INR", symbol="₹", rounding=0.01, active=True)

        cls.company = await Company.create(name="Razorpay Test Co", currency=cls.inr.id)

        cls.module = await Module.filter(identifier="payment_razorpay").first()
        assert cls.module is not None, "payment_razorpay module must be installed for these tests"

        cls.integration = await Integration.create(
            name="Razorpay Test Gateway",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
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

    async def test_unsigned_webhook_rejected(self):
        integration = await self.get_integration()
        payload = b'{"event":"payment.captured"}'
        self.assertFalse(await integration.verify_webhook_signature(payload, "", headers={}))

    async def test_razorpay_header_is_the_one_checked(self):
        """The route hands over whichever signature-like header it met first; the provider
        reads X-Razorpay-Signature itself."""
        integration = await self.get_integration()
        payload = b'{"event":"payment.captured"}'
        self.assertTrue(await integration.verify_webhook_signature(
            payload, "unrelated", headers={"x-razorpay-signature": self.sign(payload)}))
        self.assertFalse(await integration.verify_webhook_signature(
            payload, self.sign(payload), headers={"x-razorpay-signature": "forged"}))

    async def test_missing_webhook_secret_rejected(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Razorpay No Secret",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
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
            "payment_link.paid": "captured",
        }
        for event_type, expected in cases.items():
            payload = {"payload": {"payment": {"entity": {"id": "pay_1"}}}}
            result = await integration.process_webhook(event_type, payload)
            self.assertEqual(result["status"], expected, msg=f"event {event_type}")

    async def test_a_processed_refund_reports_what_it_returned(self):
        """A refund books exactly what it gave back — a partial Dashboard refund is that part,
        never the whole sale — and `refund.created`, which has returned nothing yet, books
        nothing."""
        integration = await self.get_integration()
        await get_model("PaymentTransaction").create(
            integration=self.integration.id, amount=2000.0, currency=self.inr.id,
            company=self.company.id, state="Captured", gateway_reference="pay_rfnd1",
        )
        processed = await integration.process_webhook("refund.processed", {"payload": {
            "refund": {"entity": {"id": "rfnd_2", "payment_id": "pay_rfnd1", "amount": 50000}},
            "payment": {"entity": {"id": "pay_rfnd1", "refund_status": "partial"}}}})
        self.assertEqual(processed["status"], "refunded")
        self.assertEqual(processed["transaction_reference"], "pay_rfnd1")
        self.assertAlmostEqual(processed["refund_amount"], 500.0, places=2)
        self.assertEqual(processed["refund_reference"], "rfnd_2")
        created = await integration.process_webhook("refund.created", {"payload": {
            "refund": {"entity": {"id": "rfnd_3", "payment_id": "pay_rfnd1", "amount": 100}},
            "payment": {"entity": {"id": "pay_rfnd1"}}}})
        self.assertEqual(created["status"], "unhandled")

    async def test_unknown_event_changes_nothing(self):
        """It used to default to "pending", which knocked a captured payment back."""
        integration = await self.get_integration()
        result = await integration.process_webhook("unknown.event", {"payload": {}})
        self.assertEqual(result["status"], "unhandled")

    async def test_an_order_payment_matches_the_stored_order(self):
        """Embedded Checkout stores the ORDER id; payment.captured names the payment and
        its order, and must match the order — reporting the payment id matched nothing."""
        await get_model("PaymentTransaction").create(
            integration=self.integration.id, amount=20.0, currency=self.inr.id,
            company=self.company.id, state="Pending", gateway_reference="order_stored1",
        )
        integration = await self.get_integration()
        result = await integration.process_webhook("payment.captured", {"payload": {"payment": {
            "entity": {"id": "pay_x1", "order_id": "order_stored1", "method": "upi"}}}})
        self.assertEqual(result["transaction_reference"], "order_stored1")
        self.assertEqual(result["payment_method_details"]["payment_id"], "pay_x1")

    async def test_a_payment_link_event_matches_the_stored_link(self):
        await get_model("PaymentTransaction").create(
            integration=self.integration.id, amount=20.0, currency=self.inr.id,
            company=self.company.id, state="Pending", gateway_reference="plink_stored1",
        )
        integration = await self.get_integration()
        result = await integration.process_webhook("payment_link.paid", {"payload": {
            "payment_link": {"entity": {"id": "plink_stored1", "order_id": "order_y"}},
            "payment": {"entity": {"id": "pay_y1", "order_id": "order_y", "method": "card"}}}})
        self.assertEqual(result["status"], "captured")
        self.assertEqual(result["transaction_reference"], "plink_stored1")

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


class TestRazorpayQr(RazorpayProviderTestBase):
    """Dynamic UPI QR for the POS / account-to-account path."""

    async def test_qr_credited_maps_to_captured_with_qr_id(self):
        await get_model("PaymentTransaction").create(
            integration=self.integration.id, amount=20.0, currency=self.inr.id,
            company=self.company.id, state="Pending", gateway_reference="qr_test123",
        )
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


class TestRazorpayReturnReadsTheStoredLink(RazorpayProviderTestBase):
    """A signed callback proves Razorpay signed it, not that it is about THIS attempt: any
    paid link's genuine callback, replayed onto this attempt's return, read as paid."""

    async def test_a_replayed_signed_callback_is_not_trusted(self):
        PaymentTransaction = get_model("PaymentTransaction")
        txn = (await PaymentTransaction.create(
            integration=self.integration.id, amount=5000.0, currency=self.inr.id,
            company=self.company.id, state="Pending", gateway_reference="plink_ours",
        ))[0]
        integration = await self.get_integration()

        # A genuine callback for SOMEONE ELSE's paid link, correctly signed.
        params = {
            "razorpay_payment_id": "pay_other",
            "razorpay_payment_link_id": "plink_other",
            "razorpay_payment_link_reference_id": "TXN-OTHER",
            "razorpay_payment_link_status": "paid",
        }
        message = "plink_other|TXN-OTHER|paid|pay_other"
        params["razorpay_signature"] = hmac.new(
            b"rzp_test_secret", message.encode(), hashlib.sha256
        ).hexdigest()

        async def fake(self, method, path, **kwargs):
            self_link = path.rsplit("/", 1)[-1]
            assert self_link == "plink_ours", path
            return {"id": "plink_ours", "status": "created", "amount": 500000,
                    "amount_paid": 0, "currency": "INR", "reference_id": txn.reference,
                    "payments": None}

        with patch.object(get_model("Integration"), "_razorpay_request", fake):
            result = await integration.process_return(params, txn)
        self.assertNotEqual(result["status"], "captured")

    async def test_a_paid_link_is_reported_with_what_it_holds(self):
        PaymentTransaction = get_model("PaymentTransaction")
        txn = (await PaymentTransaction.create(
            integration=self.integration.id, amount=5000.0, currency=self.inr.id,
            company=self.company.id, state="Pending", gateway_reference="plink_paid",
        ))[0]
        integration = await self.get_integration()

        async def fake(self, method, path, **kwargs):
            return {"id": "plink_paid", "status": "paid", "amount": 500000, "amount_paid": 500000,
                    "currency": "INR", "reference_id": txn.reference,
                    "payments": [{"payment_id": "pay_ok", "status": "captured", "method": "upi"}]}

        with patch.object(get_model("Integration"), "_razorpay_request", fake):
            result = await integration.resolve_return({}, txn)
        self.assertEqual(result["status"], "captured")
        self.assertEqual(result["gateway_reference"], "pay_ok")


class TestRazorpayAmounts(RazorpayProviderTestBase):
    """Razorpay takes the smallest sub-unit: paise for INR, the yen itself for JPY, and
    thousandths for KWD/BHD/OMR — whose last digit must be 0. Every amount used to be
    multiplied by 100, charging JPY a hundred times over and KWD a tenth."""

    async def _sent(self, currency_name, amount):
        """The `amount` an Embedded Checkout order put on the wire, and what came back."""
        currency = await get_model("Currency").filter(name=currency_name).include_archived().first()
        txn = (await get_model("PaymentTransaction").create(
            integration=self.integration.id, amount=amount, currency=currency.id,
            company=self.company.id, state="Pending",
        ))[0]
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        integration = await self.get_integration()
        sent = []

        async def fake(self, method, path, **kwargs):
            sent.append(kwargs["json"]["amount"])
            return {"id": "order_amt"}

        with patch.object(get_model("Integration"), "_razorpay_request", fake):
            await integration.create_payment_session(txn, "Embedded JS")
        return sent[0]

    async def test_minor_units_follow_the_currency(self):
        self.assertEqual(await self._sent("INR", 20.0), 2000)
        self.assertEqual(await self._sent("JPY", 2000), 2000)
        self.assertEqual(await self._sent("KWD", 99.99), 99990)

    async def test_a_three_decimal_amount_not_ending_in_zero_is_refused(self):
        with self.assertRaises(UserError):
            await self._sent("KWD", 99.991)

    async def test_what_the_gateway_holds_is_read_back_in_the_major_unit(self):
        kwd = await get_model("Currency").filter(name="KWD").include_archived().first()
        txn = (await get_model("PaymentTransaction").create(
            integration=self.integration.id, amount=99.99, currency=kwd.id,
            company=self.company.id, state="Pending", gateway_reference="order_kwd",
        ))[0]
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        integration = await self.get_integration()

        async def fake(self, method, path, **kwargs):
            return {"items": [{"id": "pay_kwd", "status": "captured", "order_id": "order_kwd",
                               "amount": 99990, "currency": "KWD", "method": "card"}]}

        with patch.object(get_model("Integration"), "_razorpay_request", fake):
            result = await integration.process_return({}, txn)
        self.assertEqual(result["amount"], 99.99)
