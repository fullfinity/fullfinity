# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A scheduled sync that fails after the fetch is recorded on the account.

A failed FETCH already marked the account Error with the reason. A failure later — importing
the statement lines, mapping them — was only logged: the account kept reading healthy while
its statements silently stopped updating. Now both say so in the same place.

Run with:
    ./fullfinity-server -c config.yaml test --module bank_feed -k test_failed_sync
"""
from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


async def _import_breaks(account):
    raise RuntimeError("statement line import failed")


class TestFailedSyncIsOnTheAccount(TestCase):
    async def test_the_account_reads_error_with_the_reason(self):
        company = await get_model("Company").filter().first()
        await company.fetch_related("currency")
        journal = await get_model("Journal").resolve_default(company.id, ["Bank", "Cash"])
        integration = (await get_model("Integration").create(
            name="Failing Feed", integration_category="Banking", provides=await get_model("Integration").provides_commands("bank_feed")))[0]
        connection = (await get_model("BankFeedConnection").create(
            name="Failing Bank", company=company.id, integration=integration.id,
            status="Connected"))[0]
        account = (await get_model("BankFeedAccount").create(
            connection=connection.id, external_id="acct-fail", name="Failing Checking",
            currency=company.currency.id, journal=journal.id))[0]

        with patch(
            "fullfinity.enterprise.bank_feed.models._statement_sync.sync_bank_account",
            _import_breaks,
        ):
            await get_model("Integration").sync_bank_feed()

        account = await get_model("BankFeedAccount").filter(id=account.id).first()
        self.assertEqual(account.status, "Error", "the account still reads healthy")
        self.assertIn("statement line import failed", account.sync_error or "")
        self.assertIsNotNone(account.next_sync_after, "a failing account is retried every tick")
