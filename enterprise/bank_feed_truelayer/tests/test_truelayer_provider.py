# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Tests for the TrueLayer bank-feed provider.

Network-free: the TrueLayer HTTP client is mocked, so these assert the request/response
mapping (especially that TrueLayer's already-signed amount is NOT flipped) and the
cooperative `_is_truelayer` delegation.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module bank_feed_truelayer
"""

from datetime import date
from unittest.mock import patch

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.bank_feed_truelayer.models._truelayer_api import TrueLayerClient


class TrueLayerTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        cls.module = await Module.filter(identifier="bank_feed_truelayer").first()
        assert cls.module is not None, "bank_feed_truelayer must be installed for these tests"
        # Auto-registration runs in update_module_list, which the test bootstrap invokes
        # before `integrations` is installed — re-run it here (integrations is installed
        # now) to create the shared Integration record, as a real deploy startup does.
        await Module.update_module_list(skip_implicit_install=True)
        cls.integration = await Integration.filter(identifier="bank_feed_truelayer").first()
        assert cls.integration is not None, "auto-registration should create the TrueLayer Integration"
        await cls.integration.update(truelayer_client_id="cid", truelayer_client_secret="sec")

    async def integ(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestTrueLayerLifecycle(TrueLayerTestBase):
    async def test_auto_registers_integration(self):
        Integration = get_model("Integration")
        auto = await Integration.filter(identifier="bank_feed_truelayer").prefetch_related("module").first()
        self.assertIsNotNone(auto)
        self.assertEqual(auto.integration_category, "Banking")
        self.assertTrue(auto.image)
        self.assertEqual(auto.module.identifier, "bank_feed_truelayer")

    async def test_capabilities(self):
        integration = await self.integ()
        self.assertTrue(await integration.supports_bank_feed())
        self.assertFalse(await integration.bank_feed_requires_institution())
        self.assertEqual(await integration.bank_feed_min_interval(), 43200)

    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        bare = await Integration.create(
            name="TrueLayer Bare", integration_category="Banking", provides=await get_model("Integration").provides_commands("bank_feed"), module=self.module.id
        )
        bare = await Integration.filter(id=bare.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await bare.enable_integration()

    async def test_non_truelayer_defers_to_super(self):
        Integration = get_model("Integration")
        other = await Integration.create(name="Other", integration_category="Banking")
        other = await Integration.filter(id=other.id).prefetch_related("module").first()
        with self.assertRaises(NotImplementedError):
            await other.create_bank_link(other)


class TestTrueLayerMapping(TrueLayerTestBase):
    async def test_amount_sign_is_preserved(self):
        # TrueLayer already signs bank-account amounts to the statement-line convention
        # (negative = money out, positive = money in) — the provider must NOT negate.
        Integration = get_model("Integration")
        purchase = Integration._truelayer_to_txn(
            {
                "transaction_id": "t1",
                "normalised_provider_transaction_id": "n1",
                "amount": -42.5,
                "currency": "GBP",
                "timestamp": "2026-07-01T09:30:00Z",
                "description": "Coffee",
                "transaction_type": "DEBIT",
            }
        )
        self.assertEqual(purchase["amount"], -42.5)  # outflow stays negative
        self.assertEqual(purchase["date"], date(2026, 7, 1))
        self.assertEqual(purchase["external_id"], "n1")  # prefers normalised id
        self.assertEqual(purchase["reference"], "n1")

        deposit = Integration._truelayer_to_txn(
            {
                "transaction_id": "t2",
                "amount": 1000.0,
                "currency": "GBP",
                "timestamp": "2026-07-02T00:00:00Z",
                "description": "Payroll",
                "merchant_name": "ACME Ltd",
                "transaction_type": "CREDIT",
            }
        )
        self.assertEqual(deposit["amount"], 1000.0)  # inflow stays positive
        self.assertEqual(deposit["external_id"], "t2")  # falls back to transaction_id
        self.assertEqual(deposit["counterparty"], "ACME Ltd")

    async def test_account_mapping(self):
        Integration = get_model("Integration")
        acc = Integration._truelayer_to_account(
            {
                "account_id": "a1",
                "display_name": "Everyday",
                "account_type": "TRANSACTION",
                "currency": "GBP",
                "account_number": {"iban": "GB29NWBK60161331926819", "number": "31926819"},
            }
        )
        self.assertEqual(acc["external_id"], "a1")
        self.assertEqual(acc["name"], "Everyday")
        self.assertEqual(acc["iban"], "GB29NWBK60161331926819")
        self.assertEqual(acc["account_number"], "31926819")
        self.assertEqual(acc["type"], "TRANSACTION")
        self.assertEqual(acc["currency"], "GBP")


class TestTrueLayerConnect(TrueLayerTestBase):
    async def test_create_bank_link_builds_oauth_url(self):
        # No API call — the connect is a plain OAuth redirect the provider builds.
        Integration = get_model("Integration")
        Company = get_model("Company")
        BankFeedConnection = get_model("BankFeedConnection")
        company = await Company.filter().first()
        integration = await self.integ()
        conn = await BankFeedConnection.create(
            name="TrueLayer", company=company.id, integration=integration.id, country="GB",
        )
        conn = await BankFeedConnection.filter(id=conn.id).first()
        await conn.update(reference="ref-xyz")
        conn = await BankFeedConnection.filter(id=conn.id).first()

        result = await integration.create_bank_link(conn)
        url = result["url"]
        # Sandbox auth host (default mode) + the OAuth params.
        self.assertTrue(url.startswith("https://auth.truelayer-sandbox.com/?"))
        self.assertIn("response_type=code", url)
        self.assertIn("client_id=cid", url)
        self.assertIn("offline_access", url)
        self.assertIn("state=ref-xyz", url)

    async def test_finalize_exchanges_code_and_maps_accounts(self):
        Integration = get_model("Integration")
        Company = get_model("Company")
        BankFeedConnection = get_model("BankFeedConnection")
        company = await Company.filter().first()
        integration = await self.integ()
        conn = await BankFeedConnection.create(
            name="TrueLayer", company=company.id, integration=integration.id, country="GB",
        )
        conn = await BankFeedConnection.filter(id=conn.id).first()

        async def fake_exchange(self, *, client_id, client_secret, code, redirect_uri):
            assert code == "auth-code-123"
            return {"access_token": "at", "refresh_token": "rt", "expires_in": 3600}

        async def fake_accounts(self, access_token):
            assert access_token == "at"
            return {"results": [
                {"account_id": "a1", "display_name": "Current", "account_type": "TRANSACTION",
                 "currency": "GBP", "account_number": {"iban": "GB00", "number": "111"}},
            ]}

        with patch.object(TrueLayerClient, "exchange_code", fake_exchange), \
                patch.object(TrueLayerClient, "get_accounts", fake_accounts):
            accounts = await integration.finalize_bank_link(conn, {"code": "auth-code-123"})

        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["external_id"], "a1")
        self.assertEqual(conn.access_token, "at")
        self.assertEqual(conn.refresh_token, "rt")
        self.assertIsNotNone(conn.consent_expires_at)

    async def test_finalize_without_code_raises(self):
        Integration = get_model("Integration")
        Company = get_model("Company")
        BankFeedConnection = get_model("BankFeedConnection")
        company = await Company.filter().first()
        integration = await self.integ()
        conn = await BankFeedConnection.create(
            name="TrueLayer", company=company.id, integration=integration.id, country="GB",
        )
        conn = await BankFeedConnection.filter(id=conn.id).first()
        with self.assertRaises(UserError):
            await integration.finalize_bank_link(conn, {})
