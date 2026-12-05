# SPDX-License-Identifier: Apache-2.0
"""Authorize.Net provider — unit tests for the parts that don't hit the live API:
webhook signature verification, event→status mapping, and the eCheck capability toggle.
(Accept Hosted token creation + settlement polling need a live sandbox account.)
"""

import hashlib
import hmac
import json
from unittest.mock import patch

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import env_ctx, get_model

SIGNATURE_KEY = "ABCD1234ABCD1234ABCD1234ABCD1234"  # hex signature key


class AuthNetTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        cls.module = await Module.filter(identifier="payment_authorize_net").first()
        assert cls.module is not None, "payment_authorize_net must be installed for these tests"
        cls.integration = await Integration.create(
            name="Authorize.Net Test", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), module=cls.module.id,
        )
        await cls.integration.update(
            authnet_api_login_id="login123",
            authnet_transaction_key="txnkey123",
            authnet_signature_key=SIGNATURE_KEY,
        )

    async def get_integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestAuthNetSignature(AuthNetTestBase):
    async def test_valid_signature_accepted(self):
        integration = await self.get_integration()
        body = b'{"eventType":"net.authorize.payment.authcapture.created"}'
        digest = hmac.new(bytes.fromhex(SIGNATURE_KEY), body, hashlib.sha512).hexdigest().upper()
        ok = await integration.verify_webhook_signature(body, "", headers={"x-anet-signature": f"sha512={digest}"})
        self.assertTrue(ok)

    async def test_tampered_signature_rejected(self):
        integration = await self.get_integration()
        body = b'{"amount":999}'
        ok = await integration.verify_webhook_signature(body, "", headers={"x-anet-signature": "sha512=DEADBEEF"})
        self.assertFalse(ok)

    async def test_unsigned_notification_rejected(self):
        """No X-ANET-Signature at all must be refused, not waved through."""
        integration = await self.get_integration()
        body = b'{"eventType":"net.authorize.payment.authcapture.created"}'
        self.assertFalse(await integration.verify_webhook_signature(body, "", headers={}))

    async def test_blank_signature_key_rejects_even_a_correctly_signed_body(self):
        """An integration with no Signature Key cannot verify anything, so it accepts nothing."""
        Integration = get_model("Integration")
        bare = await Integration.create(
            name="Authorize.Net No Key", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), module=self.module.id,
        )
        bare = await Integration.filter(id=bare.id).prefetch_related("module").first()
        body = b'{"eventType":"net.authorize.payment.authcapture.created"}'
        digest = hmac.new(bytes.fromhex(SIGNATURE_KEY), body, hashlib.sha512).hexdigest().upper()
        self.assertFalse(await bare.verify_webhook_signature(
            body, "", headers={"x-anet-signature": f"sha512={digest}"}))


class TestAuthNetWebhook(AuthNetTestBase):
    async def test_refund_and_void_map(self):
        """A refund notification books what it returned — a partial refund from the Merchant
        Interface is that part, never the whole sale — and names the refund, so the Refund
        button's own refund is recognised when it is reported back."""
        await get_model("PaymentTransaction").create(
            integration=self.integration.id, amount=50.0, state="Captured", gateway_reference="TXN-1",
        )
        integration = await self.get_integration()
        refund = await integration.process_webhook(
            "net.authorize.payment.refund.created",
            {"payload": {"invoiceNumber": "TXN-1", "authAmount": 20.00, "id": "60001"}},
        )
        self.assertEqual(refund["status"], "refunded")
        self.assertEqual(refund["transaction_reference"], "TXN-1")
        self.assertAlmostEqual(refund["refund_amount"], 20.0, places=2)
        self.assertEqual(refund["refund_reference"], "60001")
        unknown = await integration.process_webhook(
            "net.authorize.payment.refund.created",
            {"payload": {"invoiceNumber": "TXN-1"}},
        )
        self.assertEqual(unknown["status"], "unhandled")
        void = await integration.process_webhook(
            "net.authorize.payment.void.created", {"payload": {"invoiceNumber": "TXN-1"}}
        )
        self.assertEqual(void["status"], "cancelled")

    async def test_unknown_event_leaves_the_transaction_alone(self):
        integration = await self.get_integration()
        result = await integration.process_webhook(
            "net.authorize.customer.created", {"payload": {"invoiceNumber": "TXN-1"}}
        )
        self.assertEqual(result["status"], "unhandled")

    async def test_invoice_number_comes_from_the_transaction_when_the_notification_omits_it(self):
        """A notification without invoiceNumber used to match nothing and be acknowledged —
        the payment was then never recorded, since the sweep needs the trans id it carried."""
        integration = await self.get_integration()

        async def fake_details(self, trans_id):
            return {"transactionStatus": "settledSuccessfully", "method": "CC",
                    "invoiceNumber": "TXN-FROM-DETAILS"}

        with patch.object(type(integration), "_transaction_details", fake_details):
            result = await integration.process_webhook(
                "net.authorize.payment.authcapture.created", {"payload": {"id": "60000003"}},
            )
        self.assertEqual(result["transaction_reference"], "TXN-FROM-DETAILS")
        self.assertEqual(result["status"], "captured")

    async def test_echeck_authcapture_is_settling(self):
        integration = await self.get_integration()

        async def fake_details(self, trans_id):
            return {"transactionStatus": "capturedPendingSettlement", "method": "eCheck"}

        with patch.object(type(integration), "_transaction_details", fake_details):
            result = await integration.process_webhook(
                "net.authorize.payment.authcapture.created",
                {"payload": {"invoiceNumber": "TXN-2", "id": "60000001"}},
            )
        self.assertEqual(result["status"], "settling")
        self.assertEqual(result["payment_method_type"], "us_bank_account")
        self.assertEqual(result["payment_method_details"]["authnet_trans_id"], "60000001")

    async def test_card_authcapture_is_captured(self):
        integration = await self.get_integration()

        async def fake_details(self, trans_id):
            return {"transactionStatus": "capturedPendingSettlement", "method": "CC"}

        with patch.object(type(integration), "_transaction_details", fake_details):
            result = await integration.process_webhook(
                "net.authorize.payment.authcapture.created",
                {"payload": {"invoiceNumber": "TXN-3", "id": "60000002"}},
            )
        self.assertEqual(result["status"], "captured")
        self.assertEqual(result["payment_method_type"], "card")

    async def test_map_status_echeck_returned(self):
        integration = await self.get_integration()
        self.assertEqual(integration._map_status("returnedItem", is_bank=True), "returned")
        self.assertEqual(integration._map_status("settledSuccessfully", is_bank=True), "captured")
        self.assertEqual(integration._map_status("capturedPendingSettlement", is_bank=True), "settling")


class TestAuthNetCapability(AuthNetTestBase):
    async def test_supports_ach_reflects_echeck_toggle(self):
        integration = await self.get_integration()
        self.assertFalse(await integration.supports_ach())
        await integration.update(authnet_echeck_enabled=True)
        integration = await self.get_integration()
        self.assertTrue(await integration.supports_ach())
        await integration.update(authnet_echeck_enabled=False)


class TestAuthNetUnreachable(AuthNetTestBase):
    """An Authorize.Net lookup that fails must not read as a captured payment. The details
    call used to swallow the error and return {}, which the status mapping read as
    "captured" for a card — so the reconciliation sweep reported an unpaid card transaction
    as paid whenever the API was unreachable."""

    async def test_unreachable_lookup_reports_unknown_not_captured(self):
        from types import SimpleNamespace

        integration = await self.get_integration()

        async def unreachable(self, body):
            raise ConnectionError("Authorize.Net did not answer")

        txn = SimpleNamespace(
            payment_method_details={"authnet_trans_id": "60000009"},
            is_ach=False, gateway_reference="TXN-9",
        )
        with patch.object(type(integration), "_authnet_request", unreachable):
            result = await integration.fetch_transaction_status(txn)
        self.assertEqual(result["status"], "unknown")


class _HostedRequest:
    def __init__(self, params):
        self.query_params = dict(params)


class TestAuthNetHostedPageNeedsTheAttemptsSecret(AuthNetTestBase):
    """`/payment_authorize_net/pay/{ref}` hands out the one-time Accept Hosted token for an
    attempt. The reference alone (printed on memos) used to be enough to get it."""

    async def _attempt(self):
        txn = await get_model("PaymentTransaction").create(
            integration=self.integration.id, amount=75.0, state="Pending",
        )
        txn = txn[0]
        await env_ctx.get().valstore("payment_authorize_net").set(
            f"token:{txn.reference}", "HOSTED-ONE-TIME-TOKEN", ttl=60
        )
        return txn

    async def test_the_reference_alone_gets_no_hosted_token(self):
        from fullfinity.modules.payment_authorize_net.routes.hosted import AuthorizeNetController

        txn = await self._attempt()
        response = await AuthorizeNetController().pay(_HostedRequest({}), txn.reference)
        self.assertNotIn("HOSTED-ONE-TIME-TOKEN", response.body.decode())
        self.assertEqual(response.status_code, 404)

    async def test_the_attempts_secret_gets_the_hosted_page(self):
        from fullfinity.modules.payment_authorize_net.routes.hosted import AuthorizeNetController

        txn = await self._attempt()
        response = await AuthorizeNetController().pay(
            _HostedRequest({"checkout_token": txn.checkout_token}), txn.reference
        )
        self.assertIn("HOSTED-ONE-TIME-TOKEN", response.body.decode())

    async def test_the_return_does_not_redirect_without_the_secret(self):
        from fullfinity.modules.payment_authorize_net.routes.hosted import AuthorizeNetController

        txn = await self._attempt()
        await txn.update(return_path="/portal/invoices/1")
        response = await AuthorizeNetController().authorize_net_return(
            _HostedRequest({"txn": txn.reference})
        )
        self.assertNotIn("location", response.headers)
        ok = await AuthorizeNetController().authorize_net_return(
            _HostedRequest({"txn": txn.reference, "checkout_token": txn.checkout_token})
        )
        self.assertEqual(ok.headers["location"], "/portal/invoices/1")
