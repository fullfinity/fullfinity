# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Salt Edge driven end to end over REAL HTTP, against a spec-shaped mock aggregator.

The other Salt Edge tests patch `SaltEdgeClient` and assert the mapping against a dict this repo
wrote — which proves the provider agrees with itself. It cannot catch a wrong path, a
missing auth header, or the one mistake that matters most here: **the amount sign**.

The five aggregators do not agree with each other. Salt Edge sends signed amounts, credit positive, inside a `data`/`meta` envelope. The
`fetch_bank_transactions` contract is the statement-line convention — POSITIVE for money
in, NEGATIVE for money out — so every provider has to normalise, and a provider that
copies another's handling produces a ledger where every deposit is a withdrawal. It
reconciles to exactly the wrong number and raises nothing.

`tests/bank_feed_mock.py` serves Salt Edge's PUBLISHED response shapes; the Sandbox URL
points the provider at it, so its real httpx calls, URL construction and parsing all run.
Nothing here is patched.

Run with:
    ./fullfinity-server -c config.yaml test --module bank_feed_saltedge -k AgainstMock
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

        cls.currency = await Currency.filter(name="EUR").first()
        if not cls.currency:
            cls.currency = await Currency.create(
                name="EUR", symbol="€", rounding=0.01, active=True)
        cls.company = await Company.create(name=f"Salt Edge Mock Co {cls.__name__}", currency=cls.currency.id)

        cls.module = await Module.filter(identifier="bank_feed_saltedge").first()
        assert cls.module is not None, "bank_feed_saltedge must be installed for these tests"

        cls.integration = await Integration.create(
            name="Salt Edge (mock aggregator)",
            integration_category="Banking",
            provides=await get_model("Integration").provides_commands("bank_feed"),
            module=cls.module.id,
        )
        # Test mode + a Sandbox URL: every request this provider makes goes to the mock.
        await cls.integration.update(
            integration_mode="Test",
            sandbox_url=cls.base_url,
            saltedge_app_id="mock-app",
            saltedge_secret="mock-secret",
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
            external_id="300001",
        )
        connection = await Connection.filter(id=connection[0].id).first()
        await connection.update(access_token="se-token")
        account = await Account.create(
            connection=connection.id,
            company=self.company.id,
            external_id="400001",
            name="Mock Current Account",
            currency=self.currency.id,
        )
        return await Account.filter(id=account[0].id).first()


class SaltEdgeAgainstMockTest(_MockAggregatorBase):
    async def test_the_sandbox_override_is_what_the_provider_calls(self):
        """If this fails, nothing else in this file is testing what it claims to."""
        integration = await self._integration()
        self.assertIn(self.base_url, str((await integration._saltedge_client()).base_url))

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


class SaltEdgeConnectFlowAgainstMockTest(_MockAggregatorBase):
    """The connect, end to end through the REAL public callback, against a mock that refuses
    what API v6 refuses — so a v5 scope, or a return the provider cannot tie to this
    company's customer, fails here as it would against Salt Edge."""

    async def _started_connection(self):
        Connection = get_model("BankFeedConnection")
        created = await Connection.create(
            name="Mock Bank", company=self.company.id, integration=self.integration.id,
            status="Connecting", reference="the-saltedge-nonce",
        )
        connection = await Connection.filter(id=created[0].id).first()
        integration = await self._integration()
        link = await integration.create_bank_link(connection)
        await connection.save()
        self.assertTrue(link.get("url"), f"no connect url: {link}")
        return connection

    async def _return(self, connection, **query):
        from fullfinity.enterprise.bank_feed.routes.callback import BankFeedCallbackController

        await BankFeedCallbackController().handle_callback(_Request(**query), connection.id)
        return await get_model("BankFeedConnection").filter(id=connection.id).first()

    async def test_the_connect_session_speaks_v6(self):
        """v6 consent scopes, the return parameters the callback needs, and automatic
        refresh — without which the first fetch is the last."""
        seen = len(self.server.requests)
        await self._started_connection()
        sent = [r for r in self.server.requests[seen:] if r["path"] == "/connections/connect"]
        self.assertEqual(len(sent), 1)
        data = sent[0]["body"]["data"]
        self.assertEqual(data["consent"]["scopes"], ["accounts", "transactions"])
        self.assertIn("balance", data["attempt"]["fetch_scopes"])
        self.assertTrue(data["return_connection_id"])
        self.assertTrue(data["return_error_class"])
        self.assertTrue(data["automatic_refresh"])
        self.assertIn("state=the-saltedge-nonce", data["attempt"]["return_to"])

    async def test_a_return_with_a_wrong_or_missing_state_is_rejected(self):
        connection = await self._started_connection()
        seen = len(self.server.requests)

        for query in ({"connection_id": "300001"},
                      {"state": "guessed-nonce", "connection_id": "300001"}):
            after = await self._return(connection, **query)
            self.assertEqual(after.status, "Connecting", f"finalized on {query}")
            self.assertFalse(after.external_id)

        self.assertEqual(self.server.requests[seen:], [], "Salt Edge was called for an unproven return")

    async def test_the_right_state_finalizes_the_connection(self):
        connection = await self._started_connection()

        after = await self._return(connection, state="the-saltedge-nonce", connection_id="300001")

        self.assertEqual(after.status, "Connected", after.error_message)
        self.assertEqual(after.external_id, "300001", "the Salt Edge connection id was not saved")
        accounts = await get_model("BankFeedAccount").filter(connection=connection.id).all()
        self.assertEqual([a.external_id for a in accounts], ["400001"])

    async def test_another_customers_connection_is_refused(self):
        """The connection id comes back through the browser. One belonging to another
        customer of the same app must not be attached — it would feed this company someone
        else's bank lines."""
        connection = await self._started_connection()

        after = await self._return(connection, state="the-saltedge-nonce", connection_id="399999")

        self.assertNotEqual(after.status, "Connected")
        self.assertFalse(after.external_id)
        self.assertEqual(await get_model("BankFeedAccount").filter(connection=connection.id).count(), 0)

    async def test_a_return_reporting_an_error_is_not_connected(self):
        connection = await self._started_connection()

        after = await self._return(connection, state="the-saltedge-nonce",
                                   error_class="InvalidCredentials")

        self.assertEqual(after.status, "Error")
        self.assertEqual(await get_model("BankFeedAccount").filter(connection=connection.id).count(), 0)


class SaltEdgeFailureAgainstMockTest(_MockAggregatorBase):
    async def test_a_lost_connection_raises_and_asks_for_reauth(self):
        from fullfinity.enterprise.bank_feed_saltedge.models._saltedge_api import SaltEdgeError

        failing = _load_mock().serve(port=0, quiet=True, status=404)
        threading.Thread(target=failing.serve_forever, daemon=True).start()
        try:
            integration = await self._integration()
            await integration.update(
                sandbox_url=f"http://127.0.0.1:{failing.server_address[1]}")
            integration = await self._integration()
            account = await self._account()

            with self.assertRaises(SaltEdgeError) as caught:
                await integration.fetch_bank_transactions(
                    account, date_from=date.today() - timedelta(days=30))

            self.assertEqual(caught.exception.error_class, "ConnectionNotFound")
            connection = await get_model("BankFeedConnection").filter(
                id=account.connection_id).first()
            self.assertEqual(connection.status, "Reauth Required")
        finally:
            failing.shutdown()
            integration = await self._integration()
            await integration.update(sandbox_url=self.base_url)

    async def test_the_balance_comes_back_with_the_transactions(self):
        integration = await self._integration()
        account = await self._account()

        result = await integration.fetch_bank_transactions(
            account, date_from=date.today() - timedelta(days=30))

        self.assertEqual(result["balance"], 1913.12)
        self.assertEqual(result["balance_currency"], "EUR")
