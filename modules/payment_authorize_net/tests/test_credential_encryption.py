# SPDX-License-Identifier: Apache-2.0
"""Fixture for this module's `encrypt` ledger entries.

Its credentials were plain `Char` fields before they became `Encrypted`, so a database
upgraded across that change still holds every key saved before it as plain text. Replay
must encrypt those values — and leave empty and already-encrypted ones alone.

Run with:
    ./fullfinity-server -c config.yaml test --module payment_authorize_net -k encrypt
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class CredentialsEncryptedOnUpgradeTest(TestCase):
    async def test_plain_text_credentials_are_encrypted_on_upgrade(self):
        entries = await self.assert_encrypts_plaintext(
            "payment_authorize_net", lambda model: get_model(model).create(name="Credential fixture")
        )
        self.assertEqual({e["field"] for e in entries}, {'authnet_signature_key', 'authnet_transaction_key'})
