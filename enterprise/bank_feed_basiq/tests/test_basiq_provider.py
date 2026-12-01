# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Tests for the Basiq bank-feed provider.

Network-free: the Basiq HTTP client is mocked, so these assert the request/response
mapping (especially that Basiq's already-correct amount sign is NOT flipped) and the
cooperative `_is_basiq` delegation.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module bank_feed_basiq
"""

from datetime import date
from unittest.mock import patch

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.bank_feed_basiq.models._basiq_api import BasiqClient


class BasiqTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        cls.module = await Module.filter(identifier="bank_feed_basiq").first()
        assert cls.module is not None, "bank_feed_basiq must be installed for these tests"
        # Auto-registration runs in update_module_list, which the test bootstrap invokes
        # before `integrations` is installed — re-run it here (integrations is installed
        # now) to create the shared Integration record, as a real deploy startup does.
        await Module.update_module_list(skip_implicit_install=True)
        cls.integration = await Integration.filter(identifier="bank_feed_basiq").first()
        assert cls.integration is not None, "auto-registration should create the Basiq Integration"
        await cls.integration.update(basiq_api_key="cGst0000")

    async def integ(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestBasiqLifecycle(BasiqTestBase):
    async def test_auto_registers_integration(self):
        Integration = get_model("Integration")
        auto = await Integration.filter(identifier="bank_feed_basiq").prefetch_related("module").first()
        self.assertIsNotNone(auto)
        self.assertEqual(auto.integration_category, "Banking")
        self.assertTrue(auto.image)
        self.assertEqual(auto.module.identifier, "bank_feed_basiq")

    async def test_capabilities(self):
        integration = await self.integ()
        self.assertTrue(await integration.supports_bank_feed())
        self.assertFalse(await integration.bank_feed_requires_institution())
        self.assertEqual(await integration.bank_feed_min_interval(), 6 * 3600)

    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        bare = await Integration.create(name="Basiq Bare", integration_category="Banking", provides=await get_model("Integration").provides_commands("bank_feed"), module=self.module.id)
        bare = await Integration.filter(id=bare.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await bare.enable_integration()

    async def test_non_basiq_defers_to_super(self):
        Integration = get_model("Integration")
        other = await Integration.create(name="Other", integration_category="Banking")
        other = await Integration.filter(id=other.id).prefetch_related("module").first()
        with self.assertRaises(NotImplementedError):
            await other.create_bank_link(other)


class TestBasiqMapping(BasiqTestBase):
    async def test_amount_sign_is_preserved(self):
        # Basiq amounts already follow the statement-line convention: negative = money
        # OUT (debit), positive = money IN (credit). Do NOT flip.
        Integration = get_model("Integration")
        debit = Integration._basiq_to_txn(
            {"id": "t1", "amount": "-42.50", "currency": "AUD", "postDate": "2026-07-01T00:00:00Z",
             "description": "Coffee", "status": "posted", "direction": "debit"}
        )
        self.assertEqual(debit["amount"], -42.5)  # outflow stays negative
        self.assertEqual(debit["date"], date(2026, 7, 1))
        self.assertEqual(debit["external_id"], "t1")
        self.assertEqual(debit["reference"], "t1")
        self.assertFalse(debit["pending"])

        credit = Integration._basiq_to_txn(
            {"id": "t2", "amount": "1000.00", "currency": "AUD", "postDate": "2026-07-02T00:00:00Z",
             "description": "Payroll", "status": "pending", "direction": "credit"}
        )
        self.assertEqual(credit["amount"], 1000.0)  # inflow stays positive
        self.assertTrue(credit["pending"])

    async def test_account_mapping(self):
        Integration = get_model("Integration")
        acc = Integration._basiq_to_account(
            {"id": "a1", "name": "Everyday", "accountNo": "111-222-333",
             "class": {"type": "transaction"}, "currency": "AUD", "balance": "500.00"}
        )
        self.assertEqual(acc["external_id"], "a1")
        self.assertEqual(acc["account_number"], "111-222-333")
        self.assertEqual(acc["type"], "transaction")
        self.assertEqual(acc["currency"], "AUD")
        self.assertEqual(acc["balance"], 500.0)

    async def test_pick_connection_prefers_active(self):
        Integration = get_model("Integration")
        chosen = Integration._basiq_pick_connection(
            [{"id": "c1", "status": "invalid"}, {"id": "c2", "status": "active"}]
        )
        self.assertEqual(chosen["id"], "c2")
        # Newest (last) wins when none are active/pending.
        chosen = Integration._basiq_pick_connection(
            [{"id": "c1", "status": "invalid"}, {"id": "c2", "status": "invalid"}]
        )
        self.assertEqual(chosen["id"], "c2")


class TestBasiqConnect(BasiqTestBase):
    async def test_create_bank_link_returns_hosted_url(self):
        Integration = get_model("Integration")
        Company = get_model("Company")
        BankFeedConnection = get_model("BankFeedConnection")
        company = await Company.filter().first()
        integration = await self.integ()
        conn = await BankFeedConnection.create(
            name="Basiq", company=company.id, integration=integration.id, country="AU",
        )
        conn = await BankFeedConnection.filter(id=conn.id).first()
        conn.reference = "ref-xyz"

        async def fake_token(self, scope, user_id=None):
            if scope == "SERVER_ACCESS":
                return {"access_token": "srv-tok", "expires_in": 3600}
            assert scope == "CLIENT_ACCESS"
            assert user_id == "u-1"
            return {"access_token": "cli-tok", "expires_in": 3600}

        async def fake_create_user(self, token, *, email):
            return {"id": "u-1"}

        with patch.object(BasiqClient, "token", fake_token), \
             patch.object(BasiqClient, "create_user", fake_create_user):
            result = await integration.create_bank_link(conn)

        self.assertIn("https://consent.basiq.io/home?", result["url"])
        self.assertIn("token=cli-tok", result["url"])
        self.assertIn("action=connect", result["url"])
        self.assertIn("state=ref-xyz", result["url"])
        self.assertEqual((conn.provider_data or {}).get("user_id"), "u-1")
