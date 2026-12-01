# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Tests for the Salt Edge bank-feed provider.

Network-free: the Salt Edge HTTP client is mocked, so these assert the request/response
mapping (especially the amount sign — Salt Edge already matches the statement-line
convention, so it is NOT flipped) and the cooperative `_is_saltedge` delegation.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module bank_feed_saltedge
"""

from datetime import date
from unittest.mock import patch

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.bank_feed_saltedge.models._saltedge_api import SaltEdgeClient


class SaltEdgeTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        cls.module = await Module.filter(identifier="bank_feed_saltedge").first()
        assert cls.module is not None, "bank_feed_saltedge must be installed for these tests"
        # Auto-registration runs in update_module_list, which the test bootstrap invokes
        # before `integrations` is installed — re-run it here (integrations is installed
        # now) to create the shared Integration record, as a real deploy startup does.
        await Module.update_module_list(skip_implicit_install=True)
        cls.integration = await Integration.filter(identifier="bank_feed_saltedge").first()
        assert cls.integration is not None, "auto-registration should create the Salt Edge Integration"
        await cls.integration.update(saltedge_app_id="app", saltedge_secret="sec")

    async def integ(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestSaltEdgeLifecycle(SaltEdgeTestBase):
    async def test_auto_registers_integration(self):
        Integration = get_model("Integration")
        auto = await Integration.filter(identifier="bank_feed_saltedge").prefetch_related("module").first()
        self.assertIsNotNone(auto)
        self.assertEqual(auto.integration_category, "Banking")
        self.assertTrue(auto.image)
        self.assertEqual(auto.module.identifier, "bank_feed_saltedge")

    async def test_capabilities(self):
        integration = await self.integ()
        self.assertTrue(await integration.supports_bank_feed())
        self.assertFalse(await integration.bank_feed_requires_institution())
        self.assertEqual(await integration.bank_feed_min_interval(), 6 * 3600)

    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        bare = await Integration.create(name="SE Bare", integration_category="Banking", provides=await get_model("Integration").provides_commands("bank_feed"), module=self.module.id)
        bare = await Integration.filter(id=bare.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await bare.enable_integration()

    async def test_non_saltedge_defers_to_super(self):
        Integration = get_model("Integration")
        other = await Integration.create(name="Other", integration_category="Banking")
        other = await Integration.filter(id=other.id).prefetch_related("module").first()
        with self.assertRaises(NotImplementedError):
            await other.create_bank_link(other)


class TestSaltEdgeMapping(SaltEdgeTestBase):
    async def test_amount_sign_is_not_flipped(self):
        # Salt Edge already matches the statement-line convention: positive = money IN,
        # negative = money OUT. So it must be carried through unchanged.
        Integration = get_model("Integration")
        deposit = Integration._saltedge_to_txn(
            {"id": 11, "amount": 1000.0, "currency_code": "EUR",
             "made_on": "2026-07-02", "description": "Payroll", "status": "posted"}
        )
        self.assertEqual(deposit["amount"], 1000.0)  # inflow stays positive
        self.assertEqual(deposit["date"], date(2026, 7, 2))
        self.assertEqual(deposit["external_id"], "11")
        self.assertFalse(deposit["pending"])

        purchase = Integration._saltedge_to_txn(
            {"id": 12, "amount": -42.5, "currency_code": "EUR",
             "made_on": "2026-07-01", "description": "Coffee", "status": "pending"}
        )
        self.assertEqual(purchase["amount"], -42.5)  # outflow stays negative
        self.assertTrue(purchase["pending"])

    async def test_account_mapping(self):
        Integration = get_model("Integration")
        acc = Integration._saltedge_to_account(
            {"id": 55, "name": "Everyday", "nature": "account", "currency_code": "GBP",
             "balance": 500.0, "extra": {"iban": "GB00XXXX", "account_number": "12345678"}}
        )
        self.assertEqual(acc["external_id"], "55")
        self.assertEqual(acc["name"], "Everyday")
        self.assertEqual(acc["type"], "account")
        self.assertEqual(acc["currency"], "GBP")
        self.assertEqual(acc["iban"], "GB00XXXX")
        self.assertEqual(acc["account_number"], "12345678")
        self.assertEqual(acc["balance"], 500.0)


class TestSaltEdgeConnect(SaltEdgeTestBase):
    async def test_create_bank_link_returns_connect_url(self):
        Integration = get_model("Integration")
        Company = get_model("Company")
        BankFeedConnection = get_model("BankFeedConnection")
        company = await Company.filter().first()
        integration = await self.integ()
        conn = await BankFeedConnection.create(
            name="Salt Edge", company=company.id, integration=integration.id, country="GB",
            reference="nonce-saltedge", status="Connecting",
        )
        conn = await BankFeedConnection.filter(id=conn.id).first()

        async def fake_create_customer(self, identifier):
            assert identifier == f"ff-company-{conn.company_id}"
            return {"data": {"id": 777}}

        async def fake_connect(self, **kwargs):
            assert kwargs["customer_id"] == "777"
            # Salt Edge echoes nothing of ours, so the connect nonce rides in the return URL.
            assert kwargs["return_to"].endswith(
                f"/api/bank_feed/callback/{conn.id}?state=nonce-saltedge"
            ), kwargs["return_to"]
            return {"data": {"connect_url": "https://saltedge.example/connect/abc",
                             "expires_at": "2026-07-16T12:00:00Z"}}

        with patch.object(SaltEdgeClient, "create_customer", fake_create_customer), \
                patch.object(SaltEdgeClient, "create_connect_session", fake_connect):
            result = await integration.create_bank_link(conn)
        self.assertEqual(result["url"], "https://saltedge.example/connect/abc")
        self.assertEqual((conn.provider_data or {}).get("customer_id"), "777")
