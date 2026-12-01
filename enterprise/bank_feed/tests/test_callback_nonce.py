# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The public bank-connect callback finalizes ONLY the attempt whose nonce it is shown.

The route is unauthenticated and connection ids are sequential, so the echoed nonce is the
only proof that the returning browser is the one a user of the connection's company sent to
the bank. Each case below once let a stranger attach their own bank grant (and so their own
transaction lines) to someone else's connection.
"""

from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.enterprise.bank_feed.routes.callback import BankFeedCallbackController


class _Request:
    def __init__(self, **query):
        self.query_params = query


class TestCallbackNonce(TestCase):
    async def setUp(self):
        await super().setUp()
        company = await get_model("Company").filter().first()
        self.integration = await get_model("Integration").create(
            name="Callback Nonce Feed", integration_category="Banking", provides=await get_model("Integration").provides_commands("bank_feed"),
        )
        created = await get_model("BankFeedConnection").create(
            name="Victim Bank", company=company.id, integration=self.integration.id,
            status="Connecting", reference="the-real-nonce",
        )
        self.connection_id = created.id
        self.finalized = []

    async def _call(self, **query):
        finalized = self.finalized

        async def fake_finalize(integration, connection, params):
            finalized.append(dict(params))
            return [{"external_id": "attacker-acct", "name": "Attacker Account"}]

        with patch.object(get_model("Integration"), "finalize_bank_link", fake_finalize):
            await BankFeedCallbackController().handle_callback(
                _Request(**query), self.connection_id
            )
        return await get_model("BankFeedConnection").filter(id=self.connection_id).first()

    async def test_a_return_without_the_nonce_finalizes_nothing(self):
        connection = await self._call(code="attacker-code")
        self.assertEqual(self.finalized, [], "finalized a connection on an unproven return")
        self.assertEqual(connection.status, "Connecting")

    async def test_a_wrong_nonce_finalizes_nothing(self):
        connection = await self._call(state="guessed", code="attacker-code")
        self.assertEqual(self.finalized, [])
        self.assertEqual(connection.status, "Connecting")

    async def test_the_right_nonce_finalizes_once_and_is_burnt(self):
        connection = await self._call(state="the-real-nonce", code="real-code")
        self.assertEqual(len(self.finalized), 1)
        self.assertEqual(connection.status, "Connected")
        self.assertFalse(connection.reference, "the nonce survived its use")

        # Replaying the very same return must not finalize the connection a second time.
        await self._call(state="the-real-nonce", code="attacker-code")
        self.assertEqual(len(self.finalized), 1, "a used nonce finalized the connection again")

    async def test_a_ref_echo_is_accepted(self):
        """GoCardless echoes the requisition reference as `ref`, not `state`."""
        connection = await self._call(ref="the-real-nonce")
        self.assertEqual(len(self.finalized), 1)
        self.assertEqual(connection.status, "Connected")

    async def test_a_connected_connection_cannot_be_finalized_again(self):
        connection = await get_model("BankFeedConnection").filter(id=self.connection_id).first()
        await connection.update(status="Connected")
        await self._call(state="the-real-nonce", connection_id="attacker-se-conn")
        self.assertEqual(self.finalized, [], "re-finalized an already-connected connection")
