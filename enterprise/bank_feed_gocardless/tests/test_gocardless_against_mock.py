# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""GoCardless driven end to end over REAL HTTP, against a spec-shaped mock aggregator.

The other GoCardless tests patch `GoCardlessClient` and assert the mapping against a dict this repo
wrote — which proves the provider agrees with itself. It cannot catch a wrong path, a
missing auth header, or the one mistake that matters most here: **the amount sign**.

The five aggregators do not agree with each other. GoCardless sends signed amounts as STRINGS inside `transactionAmount`. The
`fetch_bank_transactions` contract is the statement-line convention — POSITIVE for money
in, NEGATIVE for money out — so every provider has to normalise, and a provider that
copies another's handling produces a ledger where every deposit is a withdrawal. It
reconciles to exactly the wrong number and raises nothing.

`tests/bank_feed_mock.py` serves GoCardless's PUBLISHED response shapes; the Sandbox URL
points the provider at it, so its real httpx calls, URL construction and parsing all run.
Nothing here is patched.

Run with:
    ./fullfinity-server -c config.yaml test --module bank_feed_gocardless -k AgainstMock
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


class GoCardlessAgainstMockTest(TestCase):
    """One mock aggregator per class, on an ephemeral port so parallel runs never collide."""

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
        cls.company = await Company.create(name="GoCardless Mock Co", currency=cls.currency.id)

        cls.module = await Module.filter(identifier="bank_feed_gocardless").first()
        assert cls.module is not None, "bank_feed_gocardless must be installed for these tests"

        cls.integration = await Integration.create(
            name="GoCardless (mock aggregator)",
            integration_category="Banking",
            provides=await get_model("Integration").provides_commands("bank_feed"),
            module=cls.module.id,
        )
        # Test mode + a Sandbox URL: every request this provider makes goes to the mock.
        await cls.integration.update(
            integration_mode="Test",
            sandbox_url=cls.base_url,
            gocardless_secret_id="mock-id",
            gocardless_secret_key="mock-key",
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
            external_id="req-mock",
        )
        connection = await Connection.filter(id=connection[0].id).first()
        await connection.update(access_token="gc-access-mock")
        account = await Account.create(
            connection=connection.id,
            company=self.company.id,
            external_id="gcacc-mock-checking",
            name="Mock Current Account",
            currency=self.currency.id,
        )
        return await Account.filter(id=account[0].id).first()

    async def test_the_sandbox_override_is_what_the_provider_calls(self):
        """If this fails, nothing else in this file is testing what it claims to."""
        integration = await self._integration()
        self.assertIn(self.base_url, str((await integration._gocardless_base_url())))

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
