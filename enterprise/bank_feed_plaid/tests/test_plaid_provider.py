# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Tests for the Plaid bank-feed provider.

Network-free: the Plaid HTTP client is mocked, so these assert the request/response
mapping (especially the amount sign flip) and the cooperative `_is_plaid` delegation.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module bank_feed_plaid
"""

from datetime import date
from unittest.mock import patch

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.bank_feed_plaid.models._plaid_api import PlaidClient


class PlaidTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        cls.module = await Module.filter(identifier="bank_feed_plaid").first()
        assert cls.module is not None, "bank_feed_plaid must be installed for these tests"
        # The manifest→Integration auto-registration runs inside update_module_list, which
        # the test bootstrap invokes BEFORE `integrations` is installed — so re-run it here
        # (integrations is installed now) to create the shared Integration record, exactly
        # as a real deploy's startup scan does.
        await Module.update_module_list(skip_implicit_install=True)
        cls.integration = await Integration.filter(identifier="bank_feed_plaid").first()
        assert cls.integration is not None, "auto-registration should create the Plaid Integration"
        await cls.integration.update(plaid_client_id="cid", plaid_secret="sec")

    async def integ(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestPlaidLifecycle(PlaidTestBase):
    async def test_auto_registers_integration(self):
        Integration = get_model("Integration")
        auto = await Integration.filter(identifier="bank_feed_plaid").prefetch_related("module").first()
        self.assertIsNotNone(auto)
        self.assertEqual(auto.integration_category, "Banking")
        self.assertTrue(auto.image)
        self.assertEqual(auto.module.identifier, "bank_feed_plaid")

    async def test_capabilities(self):
        integration = await self.integ()
        self.assertTrue(await integration.supports_bank_feed())
        self.assertFalse(await integration.bank_feed_requires_institution())
        self.assertEqual(await integration.bank_feed_min_interval(), 3600)

    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        bare = await Integration.create(name="Plaid Bare", integration_category="Banking", provides=await get_model("Integration").provides_commands("bank_feed"), module=self.module.id)
        bare = await Integration.filter(id=bare.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await bare.enable_integration()

    async def test_non_plaid_defers_to_super(self):
        Integration = get_model("Integration")
        other = await Integration.create(name="Other", integration_category="Banking")
        other = await Integration.filter(id=other.id).prefetch_related("module").first()
        with self.assertRaises(NotImplementedError):
            await other.create_bank_link(other)


class TestPlaidMapping(PlaidTestBase):
    async def test_amount_sign_is_flipped(self):
        # Plaid: positive = money OUT. Statement line: positive = deposit (money IN).
        Integration = get_model("Integration")
        purchase = Integration._plaid_to_txn(
            {"transaction_id": "t1", "account_id": "a1", "amount": 42.5,
             "iso_currency_code": "USD", "date": "2026-07-01", "name": "Coffee", "pending": False}
        )
        self.assertEqual(purchase["amount"], -42.5)  # outflow → negative line
        self.assertEqual(purchase["date"], date(2026, 7, 1))
        self.assertEqual(purchase["external_id"], "t1")

        deposit = Integration._plaid_to_txn(
            {"transaction_id": "t2", "account_id": "a1", "amount": -1000.0,
             "iso_currency_code": "USD", "date": "2026-07-02", "name": "Payroll", "pending": False}
        )
        self.assertEqual(deposit["amount"], 1000.0)  # inflow → positive line

    async def test_account_mapping(self):
        Integration = get_model("Integration")
        acc = Integration._plaid_to_account(
            {"account_id": "a1", "name": "Everyday", "mask": "1234", "type": "depository",
             "subtype": "checking", "balances": {"current": 500.0, "iso_currency_code": "USD"}}
        )
        self.assertEqual(acc["external_id"], "a1")
        self.assertEqual(acc["mask"], "1234")
        self.assertEqual(acc["type"], "checking")
        self.assertEqual(acc["currency"], "USD")
        self.assertEqual(acc["balance"], 500.0)

    async def test_credit_balance_is_what_is_owed(self):
        """Plaid reports a card's `current` as the amount owed; on the statements it is a
        negative balance."""
        Integration = get_model("Integration")
        acc = Integration._plaid_to_account(
            {"account_id": "c1", "name": "Card", "type": "credit", "subtype": "credit card",
             "balances": {"current": 410.25, "iso_currency_code": "USD"}}
        )
        self.assertEqual(acc["balance"], -410.25)


class TestPlaidConnect(PlaidTestBase):
    async def test_create_bank_link_returns_hosted_url(self):
        Integration = get_model("Integration")
        Company = get_model("Company")
        BankFeedConnection = get_model("BankFeedConnection")
        company = await Company.filter().first()
        integration = await self.integ()
        conn = await BankFeedConnection.create(
            name="Plaid", company=company.id, integration=integration.id, country="US",
            reference="nonce-plaid", status="Connecting",
        )
        conn = await BankFeedConnection.filter(id=conn.id).first()

        async def fake_create(self, **kwargs):
            assert kwargs["country_codes"] == ["US"]
            assert "hosted" in kwargs and kwargs["hosted"]
            # Plaid echoes nothing of ours, so the connect nonce rides in the return URL.
            assert kwargs["completion_redirect_uri"].endswith(
                f"/api/bank_feed/callback/{conn.id}?state=nonce-plaid"
            ), kwargs["completion_redirect_uri"]
            return {"link_token": "link-abc", "hosted_link_url": "https://plaid.example/hosted/abc"}

        with patch.object(PlaidClient, "link_token_create", fake_create):
            result = await integration.create_bank_link(conn)
        self.assertEqual(result["url"], "https://plaid.example/hosted/abc")
        self.assertEqual((conn.provider_data or {}).get("link_token"), "link-abc")
