# SPDX-License-Identifier: Apache-2.0
"""
Tests for the Mollie payment provider (MollieIntegration).

Mollie's classic webhooks carry no signature — verification deliberately
returns True and the real status is fetched from the Mollie API inside
process_webhook. The network-free surface covered here is: the signatureless
verify contract, the missing-payment-id guard in process_webhook, credential
validation, and client config. HTTP-backed methods (create_payment_session,
refund_transaction, and the status-fetch path of process_webhook) are out of
scope here.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module payment_mollie
"""

from unittest.mock import patch

import httpx

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class MollieProviderTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        Company = get_model("Company")
        Currency = get_model("Currency")

        cls.eur = await Currency.filter(name="EUR").include_archived().first()
        if not cls.eur:
            cls.eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)

        cls.company = await Company.create(name="Mollie Test Co", currency=cls.eur.id)

        cls.module = await Module.filter(identifier="payment_mollie").first()
        assert cls.module is not None, "payment_mollie module must be installed for these tests"

        cls.integration = await Integration.create(
            name="Mollie Test Gateway",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            module=cls.module.id,
        )
        await cls.integration.update(mollie_api_key="test_mollie_key")

    async def get_integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestMollieWebhook(MollieProviderTestBase):
    """Mollie's classic payment webhook is unsigned (its signed next-gen webhooks do not yet
    carry payment events — Mollie says to keep classic webhooks for payments). So the body
    is a HINT: the payment is re-read from Mollie with our key, and nothing the body claims
    is believed. These pin that a forged call cannot move a transaction."""

    async def test_verify_signature_always_true(self):
        # There is nothing to verify; the security is the re-fetch below.
        integration = await self.get_integration()
        result = await integration.verify_webhook_signature(b"id=tr_123", "")
        self.assertTrue(result)

    async def test_process_webhook_without_payment_id_changes_nothing(self):
        integration = await self.get_integration()
        result = await integration.process_webhook("", {})
        self.assertEqual(result["status"], "unhandled")
        self.assertIsNone(result["transaction_reference"])

    async def test_a_malformed_id_is_never_sent_to_mollie(self):
        integration = await self.get_integration()
        calls = []

        async def spy(self, method, path, **kwargs):
            calls.append(path)
            return {}

        with patch.object(get_model("Integration"), "_mollie_request", spy):
            result = await integration.process_webhook("", {"id": "../methods"})
        self.assertEqual(calls, [])
        self.assertEqual(result["status"], "unhandled")

    async def test_a_forged_id_mollie_does_not_know_is_rejected(self):
        integration = await self.get_integration()

        async def not_found(self, method, path, **kwargs):
            request = httpx.Request(method, "https://api.mollie.com/v2" + path)
            raise httpx.HTTPStatusError(
                "404", request=request, response=httpx.Response(404, request=request))

        with patch.object(get_model("Integration"), "_mollie_request", not_found):
            result = await integration.process_webhook("", {"id": "tr_forged123"})
        self.assertEqual(result["status"], "unhandled")
        self.assertIsNone(result["transaction_reference"])

    async def test_what_the_body_claims_is_ignored(self):
        """A forged body saying "paid" for a payment Mollie reports open stays pending."""
        integration = await self.get_integration()

        async def still_open(self, method, path, **kwargs):
            return {"id": "tr_open123", "status": "open",
                    "amount": {"currency": "EUR", "value": "10.00"}}

        with patch.object(get_model("Integration"), "_mollie_request", still_open):
            result = await integration.process_webhook(
                "", {"id": "tr_open123", "status": "paid", "amount": "10.00"})
        self.assertEqual(result["status"], "pending")

    async def test_a_mollie_outage_is_retried_not_acknowledged(self):
        """A 5xx from Mollie raises, so the webhook route answers 500 and Mollie retries."""
        integration = await self.get_integration()

        async def down(self, method, path, **kwargs):
            request = httpx.Request(method, "https://api.mollie.com/v2" + path)
            raise httpx.HTTPStatusError(
                "503", request=request, response=httpx.Response(503, request=request))

        with patch.object(get_model("Integration"), "_mollie_request", down):
            with self.assertRaises(httpx.HTTPStatusError):
                await integration.process_webhook("", {"id": "tr_any123"})


class TestMollieMisc(MollieProviderTestBase):
    async def test_enable_requires_api_key(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Mollie Unconfigured",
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
