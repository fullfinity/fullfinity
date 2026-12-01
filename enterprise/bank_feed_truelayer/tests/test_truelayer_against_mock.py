# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""TrueLayer driven end to end over REAL HTTP, against a spec-shaped mock aggregator.

The other TrueLayer tests patch `TrueLayerClient` and assert the mapping against a dict this repo
wrote — which proves the provider agrees with itself. It cannot catch a wrong path, a
missing auth header, or the one mistake that matters most here: **the amount sign**.

The five aggregators do not agree with each other. TrueLayer sends amounts already in statement convention, with a DEBIT/CREDIT type beside them. The
`fetch_bank_transactions` contract is the statement-line convention — POSITIVE for money
in, NEGATIVE for money out — so every provider has to normalise, and a provider that
copies another's handling produces a ledger where every deposit is a withdrawal. It
reconciles to exactly the wrong number and raises nothing.

`tests/bank_feed_mock.py` serves TrueLayer's PUBLISHED response shapes; the Sandbox URL
points the provider at it, so its real httpx calls, URL construction and parsing all run.
Nothing here is patched.

Run with:
    ./fullfinity-server -c config.yaml test --module bank_feed_truelayer -k AgainstMock
"""

import importlib.util
import os
import threading
from datetime import date, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


def _load_mock():
    """`tests/` is not an importable package, so load the mock by path."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    spec = importlib.util.spec_from_file_location(
        "bank_feed_mock", os.path.join(root, "tests", "bank_feed_mock.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _MockAggregatorBase(TestCase):
    """One mock aggregator per class, on an ephemeral port so parallel runs never collide.
    Holds no tests itself, so each subclass runs only its own."""

    @classmethod
    async def setUpClass(cls):
        cls.server = _load_mock().serve(port=0, quiet=True)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

        Integration = get_model("Integration")
        Module = get_model("Module")
        Currency = get_model("Currency")
        Company = get_model("Company")

        cls.currency = await Currency.filter(name="GBP").first()
        if not cls.currency:
            cls.currency = await Currency.create(
                name="GBP", symbol="£", rounding=0.01, active=True)
        cls.company = await Company.create(name=f"TrueLayer Mock Co {cls.__name__}", currency=cls.currency.id)

        cls.module = await Module.filter(identifier="bank_feed_truelayer").first()
        assert cls.module is not None, "bank_feed_truelayer must be installed for these tests"

        cls.integration = await Integration.create(
            name="TrueLayer (mock aggregator)",
            integration_category="Banking",
            provides=await get_model("Integration").provides_commands("bank_feed"),
            module=cls.module.id,
        )
        # Test mode + a Sandbox URL: every request this provider makes goes to the mock.
        await cls.integration.update(
            integration_mode="Test",
            sandbox_url=cls.base_url,
            truelayer_client_id="mock-id",
            truelayer_client_secret="mock-secret",
        )

    @classmethod
    async def tearDownClass(cls):
        cls.server.shutdown()

    async def _integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()

    async def _account(self):
        """A linked connection and one account, as a completed bank link would leave them."""
        Connection = get_model("BankFeedConnection")
        Account = get_model("BankFeedAccount")
        connection = await Connection.create(
            name="Mock Bank",
            company=self.company.id,
            integration=self.integration.id,
            external_id="tl-conn-mock",
        )
        connection = await Connection.filter(id=connection[0].id).first()
        await connection.update(access_token="tl-access-mock")
        account = await Account.create(
            connection=connection.id,
            company=self.company.id,
            external_id="tlacc-mock-checking",
            name="Mock Current Account",
            currency=self.currency.id,
        )
        return await Account.filter(id=account[0].id).first()


class TrueLayerAgainstMockTest(_MockAggregatorBase):
    async def test_the_sandbox_override_is_what_the_provider_calls(self):
        """If this fails, nothing else in this file is testing what it claims to."""
        integration = await self._integration()
        self.assertIn(self.base_url, str((await integration._truelayer_hosts())))

    async def test_transactions_come_back_over_the_wire(self):
        integration = await self._integration()
        account = await self._account()

        result = await integration.fetch_bank_transactions(
            account, date_from=date.today() - timedelta(days=30))

        self.assertTrue(result.get("transactions"), f"no transactions came back: {result}")

    async def test_a_deposit_is_positive_and_a_spend_is_negative(self):
        """The contract is the STATEMENT-LINE convention, whatever the aggregator sends.

        This is the assertion the patched-transport tests cannot make, and the one whose
        failure is silent: a reversed sign reconciles to the wrong number with no error."""
        integration = await self._integration()
        account = await self._account()

        result = await integration.fetch_bank_transactions(
            account, date_from=date.today() - timedelta(days=30))
        by_sign = {}
        for txn in result["transactions"]:
            description = (txn.get("description") or "").upper()
            if "SALARY" in description or "PAYROLL" in description:
                by_sign["deposit"] = txn["amount"]
            elif "COFFEE" in description:
                by_sign["spend"] = txn["amount"]

        self.assertIn("deposit", by_sign, f"no deposit in {result['transactions']}")
        self.assertIn("spend", by_sign, f"no spend in {result['transactions']}")
        self.assertGreater(by_sign["deposit"], 0, "money IN must be positive")
        self.assertLess(by_sign["spend"], 0, "money OUT must be negative")

    async def test_an_empty_feed_is_not_an_error(self):
        """A quiet account returns no rows; a provider that treats that as a failure puts
        a working connection into an error state overnight.

        Driven against a SECOND mock started already-empty: a Sandbox URL is a base the
        provider appends to, so `?mock_empty=1` on it would land mid-path."""
        empty_server = _load_mock().serve(port=0, quiet=True, empty=True)
        threading.Thread(target=empty_server.serve_forever, daemon=True).start()
        try:
            integration = await self._integration()
            await integration.update(
                sandbox_url=f"http://127.0.0.1:{empty_server.server_address[1]}")
            integration = await self._integration()
            account = await self._account()

            result = await integration.fetch_bank_transactions(
                account, date_from=date.today() - timedelta(days=30))

            self.assertEqual(result.get("transactions"), [])
        finally:
            empty_server.shutdown()
            integration = await self._integration()
            await integration.update(sandbox_url=self.base_url)


class _Request:
    """What the callback reads off a request: its query string."""

    def __init__(self, **query):
        self.query_params = query


class TrueLayerConnectFlowAgainstMockTest(_MockAggregatorBase):
    """The connect, end to end through TrueLayer's own fixed return route: TrueLayer accepts
    only a redirect_uri registered exactly in its Console, so the route is one address and the
    connection is found by the `state` it echoes."""

    async def _started_connection(self):
        Connection = get_model("BankFeedConnection")
        created = await Connection.create(
            name="Mock Bank", company=self.company.id, integration=self.integration.id,
            status="Connecting", reference="the-truelayer-nonce",
        )
        connection = await Connection.filter(id=created[0].id).first()
        integration = await self._integration()
        link = await integration.create_bank_link(connection)
        await connection.save()
        return connection, link["url"]

    async def _return(self, connection, **query):
        from fullfinity.enterprise.bank_feed_truelayer.routes.callback import (
            TrueLayerCallbackController,
        )

        await TrueLayerCallbackController().handle_truelayer_callback(_Request(**query))
        return await get_model("BankFeedConnection").filter(id=connection.id).first()

    async def test_the_auth_link_uses_the_one_registered_address(self):
        from urllib.parse import parse_qs, urlparse

        connection, url = await self._started_connection()
        query = parse_qs(urlparse(url).query)
        redirect_uri = query["redirect_uri"][0]
        self.assertTrue(redirect_uri.endswith("/api/bank_feed/truelayer/callback"), redirect_uri)
        self.assertNotIn(str(connection.id), redirect_uri.rsplit("/", 1)[-1])
        self.assertEqual(query["state"], ["the-truelayer-nonce"])
        # Test mode offers TrueLayer's Mock Bank, the only bank a sandbox can log in to.
        self.assertIn("uk-cs-mock", query["providers"][0])
        integration = await self._integration()
        self.assertEqual(integration.truelayer_redirect_uri, redirect_uri)

    async def test_a_return_with_a_wrong_or_missing_state_is_rejected(self):
        connection, _url = await self._started_connection()
        seen = len(self.server.requests)

        for query in ({"code": "attacker-code"}, {"state": "guessed", "code": "attacker-code"}):
            after = await self._return(connection, **query)
            self.assertEqual(after.status, "Connecting", f"finalized on {query}")
            self.assertFalse(after.access_token)

        self.assertEqual(self.server.requests[seen:], [], "TrueLayer was called for an unproven return")

    async def test_the_right_state_finalizes_the_connection(self):
        connection, _url = await self._started_connection()
        seen = len(self.server.requests)

        after = await self._return(connection, state="the-truelayer-nonce", code="real-code")

        self.assertEqual(after.status, "Connected", after.error_message)
        self.assertTrue(after.access_token, "the access token was not saved")
        self.assertTrue(after.refresh_token, "the refresh token was not saved")
        exchange = [r for r in self.server.requests[seen:] if r["path"] == "/connect/token"]
        self.assertTrue(exchange[0]["body"]["redirect_uri"].endswith("/api/bank_feed/truelayer/callback"))
        accounts = await get_model("BankFeedAccount").filter(connection=connection.id).all()
        self.assertEqual([a.external_id for a in accounts], ["tlacc-mock-checking"])


class TrueLayerFailureAgainstMockTest(_MockAggregatorBase):
    async def test_a_refused_refresh_asks_for_reauth(self):
        """The consent lapsed at the bank: the refresh is refused (`invalid_grant`). Only the
        user can fix that, so the connection must say so rather than fail quietly forever."""
        from fullfinity.enterprise.bank_feed_truelayer.models._truelayer_api import TrueLayerError

        failing = _load_mock().serve(port=0, quiet=True, status=400)
        threading.Thread(target=failing.serve_forever, daemon=True).start()
        try:
            integration = await self._integration()
            await integration.update(
                sandbox_url=f"http://127.0.0.1:{failing.server_address[1]}")
            integration = await self._integration()
            account = await self._account()

            with self.assertRaises(TrueLayerError):
                await integration.fetch_bank_transactions(
                    account, date_from=date.today() - timedelta(days=30))

            connection = await get_model("BankFeedConnection").filter(
                id=account.connection_id).first()
            self.assertEqual(connection.status, "Reauth Required")
        finally:
            failing.shutdown()
            integration = await self._integration()
            await integration.update(sandbox_url=self.base_url)
