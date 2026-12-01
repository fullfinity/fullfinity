# SPDX-License-Identifier: Apache-2.0
"""
Tests for the Adyen payment provider (AdyenIntegration).

Covers the network-free surface: webhook HMAC signature verification
(HMAC-SHA256 over the fixed-order notification item fields, Base64-encoded,
HMAC key hex-decoded), webhook event -> status mapping, and credential
validation. HTTP-backed methods (create_payment_session, refund_transaction,
terminal_collect) are out of scope here.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module payment_adyen
"""

import base64
import hashlib
import hmac

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


# A hex-encoded HMAC key (as Adyen provides it).
HMAC_KEY = "DFB1EB5485895CFA84146406857104ABB4CBCABDC8AAF103A624C8F6A3EAAB00"


def adyen_sign(item: dict, key_hex: str = HMAC_KEY) -> str:
    """Reference implementation of Adyen's HMAC over a NotificationRequestItem,
    mirroring AdyenIntegration._adyen_compute_hmac."""
    amount = item.get("amount", {}) or {}

    def esc(value) -> str:
        text = "" if value is None else str(value)
        return text.replace("\\", "\\\\").replace(":", "\\:")

    fields = [
        item.get("pspReference"),
        item.get("originalReference"),
        item.get("merchantAccountCode"),
        item.get("merchantReference"),
        amount.get("value"),
        amount.get("currency"),
        item.get("eventCode"),
        item.get("success"),
    ]
    signing_string = ":".join(esc(f) for f in fields)
    digest = hmac.new(bytes.fromhex(key_hex), signing_string.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def make_item(**overrides) -> dict:
    item = {
        "pspReference": "PSP123456789",
        "merchantAccountCode": "TestMerchant",
        "merchantReference": "TXN-0001",
        "amount": {"value": 1000, "currency": "USD"},
        "eventCode": "AUTHORISATION",
        "success": "true",
    }
    item.update(overrides)
    return item


def make_payload(item: dict, sign: bool = True) -> dict:
    if sign:
        item = dict(item)
        item["additionalData"] = dict(item.get("additionalData") or {})
        item["additionalData"]["hmacSignature"] = adyen_sign(item)
    return {"notificationItems": [{"NotificationRequestItem": item}]}


class AdyenProviderTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        Company = get_model("Company")
        Currency = get_model("Currency")

        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.company = await Company.create(name="Adyen Test Co", currency=cls.usd.id)

        cls.module = await Module.filter(identifier="payment_adyen").first()
        assert cls.module is not None, "payment_adyen module must be installed for these tests"

        cls.integration = await Integration.create(
            name="Adyen Test Gateway",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=cls.module.id,
        )
        await cls.integration.update(
            adyen_api_key="adyen_api_key",
            adyen_merchant_account="TestMerchant",
            adyen_terminal_api_key="adyen_terminal_api_key",
            adyen_hmac_key=HMAC_KEY,
        )

    async def get_integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestAdyenWebhookSignature(AdyenProviderTestBase):
    async def test_valid_signature_in_payload(self):
        integration = await self.get_integration()
        payload = make_payload(make_item())
        import json

        raw = json.dumps(payload).encode()
        result = await integration.verify_webhook_signature(raw, "")
        self.assertTrue(result)

    async def test_valid_signature_in_arg(self):
        integration = await self.get_integration()
        item = make_item()
        signature = adyen_sign(item)
        payload = make_payload(item, sign=False)
        import json

        raw = json.dumps(payload).encode()
        result = await integration.verify_webhook_signature(raw, signature)
        self.assertTrue(result)

    async def test_tampered_payload_rejected(self):
        integration = await self.get_integration()
        item = make_item()
        signature = adyen_sign(item)
        # Tamper with the amount after signing.
        item["amount"]["value"] = 9999
        payload = make_payload(item, sign=False)
        import json

        raw = json.dumps(payload).encode()
        result = await integration.verify_webhook_signature(raw, signature)
        self.assertFalse(result)

    async def test_wrong_key_rejected(self):
        integration = await self.get_integration()
        item = make_item()
        wrong = adyen_sign(item, key_hex="00" * 32)
        payload = make_payload(item, sign=False)
        import json

        raw = json.dumps(payload).encode()
        result = await integration.verify_webhook_signature(raw, wrong)
        self.assertFalse(result)

    async def test_missing_signature_rejected(self):
        integration = await self.get_integration()
        payload = make_payload(make_item(), sign=False)
        import json

        raw = json.dumps(payload).encode()
        result = await integration.verify_webhook_signature(raw, "")
        self.assertFalse(result)

    async def test_missing_hmac_key_rejected(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Adyen No Key",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=self.module.id,
        )
        integration = await Integration.filter(id=integration.id).prefetch_related("module").first()
        payload = make_payload(make_item())
        import json

        raw = json.dumps(payload).encode()
        result = await integration.verify_webhook_signature(raw, "")
        self.assertFalse(result)


class TestAdyenProcessWebhook(AdyenProviderTestBase):
    async def _stored(self, reference="TXN-0001", gateway_reference="PLSTORED0001"):
        PaymentTransaction = get_model("PaymentTransaction")
        return await PaymentTransaction.create(
            reference=reference, integration=self.integration.id, amount=10.0,
            currency=self.usd.id, company=self.company.id, gateway_reference=gateway_reference,
        )

    async def test_authorisation_success_captured(self):
        """The route finds a transaction by the reference it STORED (the payment link id);
        answering with Adyen's merchant reference matched nothing and dropped the event."""
        await self._stored()
        integration = await self.get_integration()
        payload = make_payload(make_item(eventCode="AUTHORISATION", success="true"), sign=False)
        result = await integration.process_webhook("AUTHORISATION", payload)
        self.assertEqual(result["status"], "captured")
        self.assertEqual(result["transaction_reference"], "PLSTORED0001")
        # The PSP reference is kept: it is what a refund is made against.
        self.assertEqual(result["payment_method_details"]["payment_id"], "PSP123456789")

    async def test_a_payment_link_notification_names_its_link(self):
        integration = await self.get_integration()
        item = make_item(eventCode="AUTHORISATION", success="true", merchantReference="UNKNOWN")
        item["additionalData"] = {"paymentLinkId": "PLFROMADYEN"}
        result = await integration.process_webhook("AUTHORISATION", make_payload(item, sign=False))
        self.assertEqual(result["transaction_reference"], "PLFROMADYEN")

    async def test_another_integrations_reference_is_not_matched(self):
        Integration = get_model("Integration")
        other = await Integration.create(
            name="Adyen Other", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), module=self.module.id)
        PaymentTransaction = get_model("PaymentTransaction")
        await PaymentTransaction.create(
            reference="TXN-OTHER", integration=other.id, amount=10.0, currency=self.usd.id,
            company=self.company.id, gateway_reference="PLOTHER")
        integration = await self.get_integration()
        payload = make_payload(make_item(merchantReference="TXN-OTHER"), sign=False)
        result = await integration.process_webhook("AUTHORISATION", payload)
        self.assertIsNone(result["transaction_reference"])

    async def test_authorisation_failure_failed(self):
        integration = await self.get_integration()
        payload = make_payload(
            make_item(eventCode="AUTHORISATION", success="false", reason="Refused"), sign=False
        )
        result = await integration.process_webhook("AUTHORISATION", payload)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error_message"], "Refused")

    async def test_refund_success_refunded(self):
        integration = await self.get_integration()
        payload = make_payload(make_item(eventCode="REFUND", success="true"), sign=False)
        result = await integration.process_webhook("REFUND", payload)
        self.assertEqual(result["status"], "refunded")

    async def test_unknown_event_defaults_pending(self):
        integration = await self.get_integration()
        payload = make_payload(make_item(eventCode="CAPTURE_FAILED", success="true"), sign=False)
        result = await integration.process_webhook("CAPTURE_FAILED", payload)
        self.assertEqual(result["status"], "pending")

    async def test_card_details_extracted(self):
        integration = await self.get_integration()
        item = make_item(eventCode="AUTHORISATION", success="true")
        item["paymentMethod"] = "visa"
        item["additionalData"] = {"cardSummary": "1111"}
        payload = make_payload(item, sign=False)
        result = await integration.process_webhook("AUTHORISATION", payload)
        self.assertEqual(result["status"], "captured")
        self.assertEqual(result["payment_method_details"]["last4"], "1111")
        self.assertEqual(result["payment_method_details"]["brand"], "visa")


class TestAdyenBatchSignature(AdyenProviderTestBase):
    async def test_a_forged_item_behind_a_genuine_one_is_rejected(self):
        """Every item signs itself; a genuine first item must not vouch for the rest."""
        import json

        genuine = make_payload(make_item())["notificationItems"][0]
        forged = {"NotificationRequestItem": make_item(
            pspReference="FORGED", additionalData={"hmacSignature": "Zm9yZ2Vk"})}
        raw = json.dumps({"notificationItems": [genuine, forged]}).encode()
        integration = await self.get_integration()
        self.assertFalse(await integration.verify_webhook_signature(raw, ""))


class TestAdyenMinorUnits(TestCase):
    """Adyen's own currency table (docs.adyen.com/development-resources/currency-codes)."""

    def test_the_table(self):
        from fullfinity.modules.payment_adyen.models.adyen_provider import _adyen_major, _adyen_minor
        self.assertEqual(_adyen_minor(10.99, "EUR"), 1099)
        self.assertEqual(_adyen_minor(1500, "JPY"), 1500)
        self.assertEqual(_adyen_minor(10, "BHD"), 10000)
        self.assertEqual(_adyen_minor(5.125, "KWD"), 5125)
        self.assertEqual(_adyen_minor(1000, "CLP"), 100000)   # two decimals at Adyen, not ISO's 0
        self.assertEqual(_adyen_minor(50000, "IDR"), 50000)   # zero at Adyen, not ISO's 2
        self.assertEqual(_adyen_major(5125, "KWD"), 5.125)
        with self.assertRaises(UserError):
            _adyen_minor(10.5, "JPY")


class TestAdyenLiveEndpoint(AdyenProviderTestBase):
    async def test_live_uses_the_merchants_own_prefix(self):
        integration = await self.get_integration()
        await integration.update(integration_mode="Live", adyen_live_url_prefix="1797a841fbb37ca7-AdyenDemo")
        integration = await self.get_integration()
        self.assertEqual(
            (await integration._adyen_checkout_base_url()),
            "https://1797a841fbb37ca7-AdyenDemo-checkout-live.adyenpayments.com/checkout")

    async def test_live_without_a_prefix_refuses(self):
        integration = await self.get_integration()
        await integration.update(integration_mode="Live", adyen_live_url_prefix=None)
        integration = await self.get_integration()
        with self.assertRaises(UserError):
            (await integration._adyen_checkout_base_url())
        with self.assertRaises(UserError):
            await integration.enable_integration()

    async def test_terminals_reach_their_regions_host(self):
        integration = await self.get_integration()
        await integration.update(integration_mode="Live", adyen_terminal_region="United States")
        integration = await self.get_integration()
        self.assertEqual((await integration._adyen_terminal_base_url()), "https://device-api-live-us.adyen.com")


class TestAdyenMisc(AdyenProviderTestBase):
    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Adyen Unconfigured",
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

    async def test_supports_terminal(self):
        integration = await self.get_integration()
        self.assertTrue(await integration.supports_terminal())
