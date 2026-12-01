# SPDX-License-Identifier: Apache-2.0
"""
Credential encryption-at-rest tests.

The Google integration's secrets (google_client_secret on Integration;
google_access_token / google_refresh_token on User) use the Encrypted field type,
which stores Fernet ciphertext in the column while exposing plaintext in Python.
These tests assert the value is encrypted in the DB but transparent through the ORM,
and that legacy (pre-encryption) plaintext reads back unchanged.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module integration_google
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx


class TestCredentialEncryption(TestCase):
    async def test_secret_encrypted_at_rest_plaintext_through_orm(self):
        Integration = get_model("Integration")
        secret = "gcal-client-secret-XYZ-987"

        integ = await Integration.create(name="GCal Enc Test", google_client_secret=secret)

        # ORM read returns the plaintext.
        fetched = await Integration.filter(id=integ.id).bypass_cache().first()
        self.assertEqual(fetched.google_client_secret, secret)

        # The raw column holds prefixed ciphertext, not the plaintext.
        raw = await env_ctx.get().conn.fetchval("SELECT google_client_secret FROM integration WHERE id = $1", integ.id)
        self.assertTrue(raw.startswith("enc:v1:"))
        self.assertNotIn(secret, raw)

    async def test_update_stores_ciphertext(self):
        Integration = get_model("Integration")
        conn = env_ctx.get().conn

        integ = await Integration.create(name="GCal Update", google_client_secret="initial")
        await integ.update(google_client_secret="rotated-secret-value")

        raw = await conn.fetchval("SELECT google_client_secret FROM integration WHERE id = $1", integ.id)
        self.assertTrue(raw.startswith("enc:v1:"))
        self.assertNotIn("rotated-secret-value", raw)

        # And it still reads back as plaintext.
        fetched = await Integration.filter(id=integ.id).bypass_cache().first()
        self.assertEqual(fetched.google_client_secret, "rotated-secret-value")

    async def test_legacy_plaintext_reads_through(self):
        # A value stored before the field was encrypted (no enc: prefix) must read
        # back unchanged rather than erroring — so converting an existing Char field
        # needs no data migration.
        Integration = get_model("Integration")
        conn = env_ctx.get().conn

        integ = await Integration.create(name="GCal Legacy")
        await conn.execute(
            "UPDATE integration SET google_client_secret = $1 WHERE id = $2",
            "legacy-plaintext-secret",
            integ.id,
        )

        fetched = await Integration.filter(id=integ.id).bypass_cache().first()
        self.assertEqual(fetched.google_client_secret, "legacy-plaintext-secret")

    async def test_empty_secret_stays_null(self):
        Integration = get_model("Integration")
        integ = await Integration.create(name="GCal Empty")
        raw = await env_ctx.get().conn.fetchval("SELECT google_client_secret FROM integration WHERE id = $1", integ.id)
        self.assertIsNone(raw)


class CredentialsEncryptedOnUpgradeTest(TestCase):
    """Fixture for this module's `encrypt` ledger entries.

    The client secret and each user's access/refresh tokens were plain `Char` fields before
    they became `Encrypted`, so a database upgraded across that change still holds every
    value saved before it as plain text. Replay must encrypt those values — and leave empty
    and already-encrypted ones alone.

    Run with:
        ./fullfinity-server -c config.yaml test --module integration_google -k encrypt
    """

    async def test_plain_text_credentials_are_encrypted_on_upgrade(self):
        made = iter(range(1, 100))

        async def make(model):
            n = next(made)
            if model == "User":
                return await get_model("User").create(
                    name=f"Google Token Fixture {n}", email=f"google.token.fixture{n}@example.com"
                )
            return await get_model(model).create(name=f"Credential fixture {n}")

        entries = await self.assert_encrypts_plaintext("integration_google", make)
        self.assertEqual(
            {(e["model"], e["field"]) for e in entries},
            {
                ("Integration", "google_client_secret"),
                ("User", "google_access_token"),
                ("User", "google_refresh_token"),
            },
        )
