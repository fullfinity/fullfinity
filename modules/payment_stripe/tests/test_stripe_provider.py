# SPDX-License-Identifier: Apache-2.0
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
            provides=await get_model("Integration").provides_commands("payments"),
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
            provides=await get_model("Integration").provides_commands("payments"),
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
        listed = {"data": [{"id": "re_1", "amount": 500, "currency": "usd", "status": "succeeded"}]}

        async def refunds_api(self, method, path, idempotency_key=None, **kwargs):
            return listed

        with patch.object(get_model("Integration"), "_stripe_request", refunds_api):
            for event_type, expected in cases.items():
                payload = {"data": {"object": {"id": "ch_1", "payment_intent": "pi_1"}}}
                result = await integration.process_webhook(event_type, payload)
                self.assertEqual(result["status"], expected, msg=f"event {event_type}")
                if event_type == "charge.refunded":
                    # Refunds come one by one, by Stripe's id — never as an unnamed total.
                    self.assertEqual(result["refunds"],
                                     [{"reference": "re_1", "amount": 5.0, "status": "succeeded"}])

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


class TestStripeACHWebhook(StripeProviderTestBase):
    """process_webhook — ACH (us_bank_account) overlay: settling / returns / codes."""

    async def test_method_lock_mapping(self):
        # The picked method locks the Stripe session to exactly that method (so the
        # surcharge we quoted matches what the customer pays).
        integration = await self.get_integration()
        self.assertEqual(integration._stripe_method_types_for("Card"), ["card"])
        self.assertEqual(integration._stripe_method_types_for("Bank Account (ACH)"), ["us_bank_account"])
        self.assertIsNone(integration._stripe_method_types_for(None))
        self.assertIsNone(integration._stripe_method_types_for(""))

    async def test_supports_ach_reflects_merchant_toggle(self):
        # ACH availability is a merchant capability, not a currency: off unless enabled.
        integration = await self.get_integration()
        self.assertFalse(await integration.supports_ach())

        await integration.update(stripe_ach_enabled=True)
        integration = await self.get_integration()
        self.assertTrue(await integration.supports_ach())

        await integration.update(stripe_ach_enabled=False)

    async def test_processing_bank_debit_maps_to_settling(self):
        integration = await self.get_integration()
        payload = {"data": {"object": {"id": "pi_ach", "payment_method_types": ["us_bank_account"]}}}
        result = await integration.process_webhook("payment_intent.processing", payload)
        self.assertEqual(result["status"], "settling")

    async def test_processing_card_still_pending(self):
        # A non-bank processing event is unchanged (cards never emit it, but be safe).
        integration = await self.get_integration()
        payload = {"data": {"object": {"id": "pi_card"}}}
        result = await integration.process_webhook("payment_intent.processing", payload)
        self.assertEqual(result["status"], "pending")

    async def test_bank_debit_failure_maps_to_return_with_code(self):
        integration = await self.get_integration()
        payload = {
            "data": {
                "object": {
                    "id": "pi_ach",
                    "payment_method_types": ["us_bank_account"],
                    "last_payment_error": {"code": "insufficient_funds", "message": "NSF"},
                }
            }
        }
        result = await integration.process_webhook("payment_intent.payment_failed", payload)
        self.assertEqual(result["status"], "returned")
        self.assertEqual(result["return_code"], "R01")

    async def test_account_closed_maps_to_hard_return_code(self):
        integration = await self.get_integration()
        payload = {
            "data": {
                "object": {
                    "id": "pi_ach",
                    "payment_method_types": ["us_bank_account"],
                    "last_payment_error": {"code": "account_closed", "message": "Closed"},
                }
            }
        }
        result = await integration.process_webhook("payment_intent.payment_failed", payload)
        self.assertEqual(result["status"], "returned")
        self.assertEqual(result["return_code"], "R02")

    async def test_bank_debit_charge_failed_maps_to_return(self):
        integration = await self.get_integration()
        payload = {
            "data": {
                "object": {
                    "id": "ch_ach",
                    "payment_intent": "pi_ach",
                    "payment_method_types": ["us_bank_account"],
                    "failure_code": "account_closed",
                }
            }
        }
        result = await integration.process_webhook("charge.failed", payload)
        self.assertEqual(result["status"], "returned")
        self.assertEqual(result["return_code"], "R02")
        # charge.* events carry ch_/dp_ ids — reference must resolve to the PaymentIntent.
        self.assertEqual(result["transaction_reference"], "pi_ach")

    async def test_ach_dispute_maps_to_return_with_code(self):
        """A post-settlement return arrives as a dispute on the bank-debit charge."""
        integration = await self.get_integration()
        payload = {
            "data": {
                "object": {
                    "id": "dp_1",
                    "payment_intent": "pi_ach",
                    "reason": "debit_not_authorized",
                    "payment_method_details": {"type": "us_bank_account"},
                }
            }
        }
        result = await integration.process_webhook("charge.dispute.created", payload)
        self.assertEqual(result["status"], "returned")
        self.assertEqual(result["return_code"], "R10")
        # dispute id (dp_) must not be used as the reference — resolve to the PI.
        self.assertEqual(result["transaction_reference"], "pi_ach")

    async def test_ach_dispute_insufficient_funds_is_soft_return(self):
        integration = await self.get_integration()
        payload = {
            "data": {
                "object": {
                    "id": "dp_2",
                    "payment_intent": "pi_ach",
                    "reason": "insufficient_funds",
                    "payment_method_details": {"type": "us_bank_account"},
                }
            }
        }
        result = await integration.process_webhook("charge.dispute.created", payload)
        self.assertEqual(result["status"], "returned")
        self.assertEqual(result["return_code"], "R01")

    async def test_card_dispute_is_not_treated_as_ach_return(self):
        """charge.dispute.created also fires for card chargebacks — those must NOT be
        mapped to an ACH return (which would reverse the payment)."""
        integration = await self.get_integration()
        payload = {
            "data": {
                "object": {
                    "id": "dp_card",
                    "payment_intent": "pi_card",
                    "reason": "fraudulent",
                    "payment_method_details": {"type": "card"},
                }
            }
        }
        result = await integration.process_webhook("charge.dispute.created", payload)
        self.assertNotEqual(result["status"], "returned")
        self.assertIsNone(result["return_code"])

    async def test_bank_account_details_extracted(self):
        integration = await self.get_integration()
        payload = {
            "data": {
                "object": {
                    "id": "pi_ach",
                    "payment_method_details": {
                        "type": "us_bank_account",
                        "us_bank_account": {"bank_name": "Test Bank", "last4": "6789", "account_type": "checking"},
                    },
                }
            }
        }
        result = await integration.process_webhook("payment_intent.succeeded", payload)
        self.assertEqual(result["payment_method_type"], "us_bank_account")
        self.assertEqual(result["payment_method_details"]["bank_name"], "Test Bank")
        self.assertEqual(result["payment_method_details"]["last4"], "6789")


class TestStripeMisc(StripeProviderTestBase):
    """Credential validation, return-URL building, client config, return handling."""

    async def test_enable_requires_keys(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Stripe Unconfigured",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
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


class TestStripeFeeCapture(StripeProviderTestBase):
    """Extracting Stripe's processing fee from an expanded PaymentIntent, so a
    saved-token charge books the fee as expense (cash lands net, not gross)."""

    async def test_fee_extracted_from_expanded_balance_transaction(self):
        integ = await self.get_integration()
        intent = {
            "id": "pi_1", "status": "succeeded",
            "latest_charge": {"id": "ch_1", "balance_transaction": {"id": "txn_1", "fee": 320, "net": 9680}},
        }
        self.assertEqual(integ._stripe_fee_from_intent(intent), 3.20)  # 320 cents

    async def test_no_fee_when_not_expanded_or_absent(self):
        integ = await self.get_integration()
        self.assertIsNone(integ._stripe_fee_from_intent({"latest_charge": "ch_1"}))   # unexpanded id
        self.assertIsNone(integ._stripe_fee_from_intent({"latest_charge": {"id": "ch_1"}}))  # no bt
        self.assertIsNone(integ._stripe_fee_from_intent({}))


class TestStripeDisputeFee(StripeProviderTestBase):
    async def test_dispute_fee_extracted(self):
        integ = await self.get_integration()
        dispute = {"balance_transactions": [{"amount": -20000, "fee": 1500, "net": -21500}]}
        self.assertEqual(integ._stripe_dispute_fee(dispute), 15.0)  # 1500 cents
        self.assertEqual(integ._stripe_dispute_fee({}), 0.0)


class TestStripeReturnReadsTheStoredSession(StripeProviderTestBase):
    """The return reads the session THIS attempt created, never the one the URL names.

    A replayed `session_id` of a genuine $1 payment used to be read, found paid, and booked
    against whatever attempt the URL's `txn=` pointed at."""

    async def _txn(self, gateway_reference):
        PaymentTransaction = get_model("PaymentTransaction")
        txn = await PaymentTransaction.create(
            integration=self.integration.id, amount=5000.0, currency=self.usd.id,
            company=self.company.id, state="Pending", gateway_reference=gateway_reference,
        )
        return txn[0]

    async def test_a_replayed_session_id_is_not_read(self):
        integration = await self.get_integration()
        txn = await self._txn("cs_ours")
        read = []

        async def fake(self, method, path, **kwargs):
            read.append(path)
            session_id = path.rsplit("/", 1)[-1]
            return {
                "id": session_id, "payment_status": "paid", "amount_total": 100, "currency": "usd",
                "metadata": {"transaction_ref": "TXN-SOMEONE-ELSE"},
                "payment_intent": {"id": f"pi_{session_id}", "status": "succeeded"},
            }

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            result = await integration.process_return({"session_id": "cs_attacker"}, txn)

        self.assertEqual(read, ["/v1/checkout/sessions/cs_ours"])
        self.assertEqual(result["gateway_object"], "cs_ours")
        # What the session holds is reported, so the generic check can compare it.
        self.assertEqual(result["amount"], 1.0)
        self.assertEqual(result["currency"], "USD")

    async def test_the_verified_return_refuses_a_session_holding_less(self):
        integration = await self.get_integration()
        txn = await self._txn("cs_small")

        async def fake(self, method, path, **kwargs):
            return {
                "id": "cs_small", "payment_status": "paid", "amount_total": 100, "currency": "usd",
                "metadata": {"transaction_ref": txn.reference},
                "payment_intent": {"id": "pi_small", "status": "succeeded"},
            }

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            result = await integration.resolve_return({}, txn)
        self.assertEqual(result["status"], "unverified")

    async def test_an_embedded_return_reads_the_stored_intent(self):
        integration = await self.get_integration()
        txn = await self._txn("pi_ours")
        read = []

        async def fake(self, method, path, **kwargs):
            read.append(path)
            return {"id": path.rsplit("/", 1)[-1], "status": "succeeded", "amount": 500000,
                    "currency": "usd", "metadata": {"transaction_ref": txn.reference},
                    "payment_method_types": ["card"]}

        with patch.object(get_model("Integration"), "_stripe_request", fake):
            result = await integration.resolve_return({"payment_intent": "pi_attacker"}, txn)

        self.assertEqual(read, ["/v1/payment_intents/pi_ours"])
        self.assertEqual(result["status"], "captured")


class TestDeclineReasons(TestCase):
    """Why an off-session charge failed, in words a customer can act on — it is what the
    payment-failed email quotes. It used to be Stripe's raw JSON."""

    def test_bank_approval_is_named(self):
        from fullfinity.modules.payment_stripe.models.stripe_provider import _stripe_decline_reason
        reason = _stripe_decline_reason("authentication_required", "irrelevant")
        self.assertIn("confirm this payment", reason)

    def test_expired_card_is_named(self):
        from fullfinity.modules.payment_stripe.models.stripe_provider import _stripe_decline_reason
        self.assertIn("expired", _stripe_decline_reason("expired_card", None))

    def test_other_declines_keep_stripes_message_or_a_plain_fallback(self):
        from fullfinity.modules.payment_stripe.models.stripe_provider import _stripe_decline_reason
        self.assertEqual(_stripe_decline_reason("card_declined", "Your card was declined."),
                         "Your card was declined.")
        self.assertTrue(_stripe_decline_reason(None, None))


class TestStripeWebhookAddressShown(StripeProviderTestBase):
    """The form asks for Stripe's webhook signing secret, so it must show the address that
    Stripe signs for — it used to show it nowhere."""

    async def test_the_integration_reports_its_webhook_address(self):
        integration = await self.get_integration()
        await integration.compute_payment_webhook_url()
        self.assertTrue(integration.payment_webhook_url.endswith(f"/payment/webhook/{integration.id}"))

    def test_the_payment_form_shows_it(self):
        """Shown once, by online_payment, for every gateway that signs its webhooks — PayPal,
        Square, Adyen, Authorize.Net and Razorpay admins need the address too, and only
        Stripe's form used to show it."""
        import os
        import yaml

        modules = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        path = os.path.join(modules, "online_payment", "views", "integration_inherit.yaml")
        with open(path) as fh:
            views = yaml.safe_load(fh)
        names = [
            op["value"].get("name")
            for view in views if view.get("identifier") == "payment_integration_form_view"
            for op in view["arch"]["operations"]
        ]
        self.assertIn("payment_webhook_url", names)


class TestStripeKeysStayOnTheServer(StripeProviderTestBase):
    """The secret key and webhook secret were plain `Char` fields, sent in full to anyone
    who could read the integration — POS managers and, for Collect Payment, billing staff.
    They are `Encrypted` now: a read carries the mask, the provider still signs with the key."""

    async def test_a_billing_user_reads_the_mask_not_the_key(self):
        from fullfinity.engine.api.api import fetch_model_data
        from fullfinity.engine.fields import SECRET_MASK

        async with self.act_as_role("invoicing_user"):
            result = await fetch_model_data(
                "Integration",
                fields=["id", "stripe_publishable_key", "stripe_secret_key", "stripe_webhook_secret"],
                filter_str=f"Q(id={self.integration.id})",
            )
        rows, _count = result
        row = rows[0]
        self.assertEqual(row["stripe_secret_key"], SECRET_MASK)
        self.assertEqual(row["stripe_webhook_secret"], SECRET_MASK)
        self.assertEqual(row["stripe_publishable_key"], "pk_test_123")  # public by design

    async def test_the_provider_still_uses_the_key(self):
        integration = await self.get_integration()
        self.assertEqual(integration.stripe_secret_key, "sk_test_123")
        self.assertEqual(integration.stripe_webhook_secret, WEBHOOK_SECRET)


class _Wire:
    """Records what the provider puts on the wire, answering every call with `reply`.

    Patches the HTTP client itself (not `_stripe_request`), so the headers the request
    helper adds — the pinned version, the idempotency key — are what is asserted."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def __enter__(self):
        import httpx

        wire = self

        async def request(client, method, url, **kwargs):
            wire.calls.append({"method": method, "url": str(url), **kwargs})
            return httpx.Response(200, json=wire.reply, request=httpx.Request(method, str(url)))

        self._patch = patch.object(httpx.AsyncClient, "request", request)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()


class TestStripeRequestContract(StripeProviderTestBase):
    """What every request carries, independent of the account it reaches."""

    async def _txn(self, reference, amount=20.0, method_type=None):
        PaymentTransaction = get_model("PaymentTransaction")
        txn = await PaymentTransaction.create(
            reference=reference, integration=self.integration.id, amount=amount,
            currency=self.usd.id, company=self.company.id, payment_method_type=method_type,
            return_url="https://shop.example/thanks", cancel_url="https://shop.example/cart",
        )
        return await PaymentTransaction.filter(id=txn[0].id).first()

    async def test_every_request_pins_the_api_version(self):
        """Unpinned, Stripe answers in the account's default version — the newest one for
        an account opened today — so a shape a later version removed fails only for some
        merchants."""
        from fullfinity.modules.payment_stripe.models.stripe_provider import STRIPE_API_VERSION

        integration = await self.get_integration()
        txn = await self._txn("STRIPE-PIN-1")
        with _Wire({"id": "cs_test_pin", "url": "https://checkout.stripe.com/c/pay/x"}) as wire:
            await integration.create_payment_session(txn)
        self.assertEqual(wire.calls[0]["headers"]["Stripe-Version"], STRIPE_API_VERSION)
        self.assertTrue(STRIPE_API_VERSION.endswith(".endive"), STRIPE_API_VERSION)

    async def test_a_locked_method_uses_allowed_payment_method_types(self):
        """Endive answers a `payment_method_types` PARAMETER with a 400."""
        integration = await self.get_integration()
        txn = await self._txn("STRIPE-PIN-2", method_type="Card")
        with _Wire({"id": "cs_test_lock", "url": "https://checkout.stripe.com/c/pay/y"}) as wire:
            await integration.create_payment_session(txn)
        sent = wire.calls[0]["data"]
        self.assertEqual(sent.get("allowed_payment_method_types[0]"), "card")
        self.assertFalse([k for k in sent if k.startswith("payment_method_types")], sent)

    async def test_a_refund_carries_a_stable_idempotency_key(self):
        """A retried refund must return the first refund, not pay out twice."""
        integration = await self.get_integration()
        txn = await self._txn("STRIPE-IDEM-1")
        await txn.update(gateway_reference="pi_idem")
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()
        with _Wire({"id": "re_1"}) as wire:
            await integration.refund_transaction(txn, amount=5.0)
            await integration.refund_transaction(txn, amount=5.0)
        keys = [c["headers"].get("Idempotency-Key") for c in wire.calls]
        self.assertTrue(keys[0])
        self.assertEqual(keys[0], keys[1])
        self.assertEqual(wire.calls[0]["data"]["amount"], 500)

    async def test_a_refused_refund_names_stripes_reason_not_its_json(self):
        import httpx

        integration = await self.get_integration()
        txn = await self._txn("STRIPE-REFUSE-1")
        await txn.update(gateway_reference="pi_refuse")
        txn = await get_model("PaymentTransaction").filter(id=txn.id).first()

        async def refuse(client, method, url, **kwargs):
            return httpx.Response(
                400, json={"error": {"type": "invalid_request_error",
                                     "message": "Charge has already been refunded."}},
                request=httpx.Request(method, str(url)))

        with patch.object(httpx.AsyncClient, "request", refuse):
            result = await integration.refund_transaction(txn, amount=5.0)
        self.assertFalse(result["success"])
        self.assertIn("Charge has already been refunded.", result["error_message"])
        self.assertNotIn("{", result["error_message"])


class TestStripeMinorUnits(TestCase):
    """Stripe's minor unit per currency (docs.stripe.com/currencies) — not always cents."""

    def test_two_decimal(self):
        from fullfinity.modules.payment_stripe.models.stripe_provider import _stripe_minor
        self.assertEqual(_stripe_minor(10.99, "usd"), 1099)
        self.assertEqual(_stripe_minor(1.13, "eur"), 113)   # rounded, never truncated

    def test_zero_decimal_is_sent_as_is(self):
        from fullfinity.modules.payment_stripe.models.stripe_provider import _stripe_major, _stripe_minor
        self.assertEqual(_stripe_minor(500, "jpy"), 500)
        self.assertEqual(_stripe_minor(12000, "KRW"), 12000)
        self.assertEqual(_stripe_major(500, "jpy"), 500)

    def test_zero_decimal_fraction_is_refused(self):
        from fullfinity.modules.payment_stripe.models.stripe_provider import _stripe_minor
        with self.assertRaises(UserError):
            _stripe_minor(10.5, "jpy")

    def test_three_decimal_goes_in_steps_of_ten(self):
        from fullfinity.modules.payment_stripe.models.stripe_provider import _stripe_major, _stripe_minor
        self.assertEqual(_stripe_minor(5.12, "kwd"), 5120)
        self.assertEqual(_stripe_major(5120, "kwd"), 5.12)
        with self.assertRaises(UserError):
            _stripe_minor(5.125, "kwd")

    def test_isk_is_two_decimal_with_whole_units(self):
        from fullfinity.modules.payment_stripe.models.stripe_provider import _stripe_minor
        self.assertEqual(_stripe_minor(5, "isk"), 500)
        with self.assertRaises(UserError):
            _stripe_minor(5.5, "isk")


class TestStripeWebhookSecretRolling(StripeProviderTestBase):
    async def test_any_listed_v1_signature_is_accepted(self):
        """While a signing secret is rolled Stripe sends one `v1` per secret."""
        integration = await self.get_integration()
        payload = b'{"id":"evt_roll"}'
        good = self.sign(payload)
        ts = good.split(",")[0]
        header = f"{ts},v1={'0' * 64},{good.split(',')[1]}"
        self.assertTrue(await integration.verify_webhook_signature(payload, header))
        self.assertFalse(await integration.verify_webhook_signature(payload, f"{ts},v1={'0' * 64}"))


class TestStripeCardSetup(StripeProviderTestBase):
    """A card saved through Stripe's setup page comes back as a payment method (#373)."""

    async def test_a_completed_setup_session_yields_the_saved_card(self):
        integration = await self.get_integration()
        answers = {
            "/v1/checkout/sessions/cs_test_1": {"setup_intent": "seti_1", "customer": "cus_1"},
            "/v1/setup_intents/seti_1": {"payment_method": "pm_1"},
            "/v1/payment_methods/pm_1": {"type": "card", "card": {
                "brand": "visa", "last4": "4242", "exp_month": 12, "exp_year": 2030}},
        }

        async def stripe(self, method, path, **kwargs):
            return answers[path]

        with patch.object(get_model("Integration"), "_stripe_request", stripe):
            data = await integration.finalize_setup_session("cs_test_1", None, self.company)
        self.assertEqual(data["token_reference"], "pm_1")
        self.assertEqual(data["payment_method_details"]["last4"], "4242")
        self.assertEqual(data["payment_method_details"]["stripe_customer"], "cus_1")

    async def test_a_session_with_no_saved_card_yields_nothing(self):
        integration = await self.get_integration()

        async def stripe(self, method, path, **kwargs):
            return {"customer": "cus_1"}          # abandoned: no setup intent completed

        with patch.object(get_model("Integration"), "_stripe_request", stripe):
            self.assertEqual(
                await integration.finalize_setup_session("cs_test_2", None, self.company), {})
