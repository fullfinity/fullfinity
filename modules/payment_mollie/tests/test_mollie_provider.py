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

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class MollieProviderTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        Company = get_model("Company")
        Currency = get_model("Currency")

        cls.eur = await Currency.filter(name="EUR").first()
        if not cls.eur:
            cls.eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)

        cls.company = await Company.create(name="Mollie Test Co", currency=cls.eur.id)

        cls.module = await Module.filter(identifier="payment_mollie").first()
        assert cls.module is not None, "payment_mollie module must be installed for these tests"

        cls.integration = await Integration.create(
            name="Mollie Test Gateway",
            integration_category="Online Payment",
            company=cls.company.id,
            module=cls.module.id,
        )
        await cls.integration.update(mollie_api_key="test_mollie_key")

    async def get_integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestMollieWebhook(MollieProviderTestBase):
    async def test_verify_signature_always_true(self):
        # Mollie webhooks are unsigned; the provider accepts and re-fetches status.
        integration = await self.get_integration()
        result = await integration.verify_webhook_signature(b"id=tr_123", "")
        self.assertTrue(result)

    async def test_process_webhook_without_payment_id_is_pending(self):
        integration = await self.get_integration()
        result = await integration.process_webhook("", {})
        self.assertEqual(result["status"], "pending")
        self.assertIsNone(result["transaction_reference"])


class TestMollieMisc(MollieProviderTestBase):
    async def test_enable_requires_api_key(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Mollie Unconfigured",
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
