# SPDX-License-Identifier: Apache-2.0
"""A `Char` that becomes `Encrypted` must not leave its stored values plain text.

Changing a field to `Encrypted` changes how a value is WRITTEN, not what the column already
holds — and `Encrypted` reads an unprefixed value back unchanged, so a credential saved
before the change sits in the database and its backups as plain text with nothing to say
so. Nineteen credentials shipped exactly that way, because the schema gate exempted
`Char -> Encrypted` from `resolve`. These pin both halves of the fix:

- the gate: the conversion is a recorded change, answered only by an `encrypt` entry;
- the replay: `encrypt` rewrites what is stored, idempotently (core's own mail-server
  passwords are the fixture; every other owning module carries the same fixture).

Run with:
    ./fullfinity-server -c config.yaml test --module core -k credential_encryption
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.db import quote_identifier
from fullfinity.engine.fields import Encrypted
from fullfinity.engine.migration_helpers import encrypt_stored_plaintext
from fullfinity.engine.schema_baseline import (
    _is_retype,
    diff_surface,
    encryption_retypes,
    is_encryption,
    uncovered_release_breaks,
)
from fullfinity.engine.schema_changes import FIXTURE_REQUIRED_ACTIONS, VALID_ACTIONS
from fullfinity.engine.testing import TestCase

CHAR = {"type": "Char", "related_model": None, "max_length": 255, "module": "acme"}
ENCRYPTED = {"type": "Encrypted", "related_model": None, "max_length": 2048, "module": "acme"}


def _surface(field_props):
    return {"Integration": {"__table__": "integration", "__module__": "integrations",
                            "acme_secret": field_props}}


class EncryptionGateTest(TestCase):
    """`Char -> Encrypted` is a change the gate refuses until an `encrypt` entry records it."""

    async def test_char_to_encrypted_is_a_retype(self):
        # The exemption that let nineteen credentials through unencrypted.
        self.assertTrue(_is_retype(CHAR, ENCRYPTED))
        drift = diff_surface(_surface(CHAR), _surface(ENCRYPTED))
        self.assertEqual(len(drift["retyped"]), 1)

    async def test_it_is_recognised_as_an_encryption(self):
        self.assertTrue(is_encryption(CHAR, ENCRYPTED))
        drift = diff_surface(_surface(CHAR), _surface(ENCRYPTED))
        self.assertEqual(
            encryption_retypes(_surface(CHAR), _surface(ENCRYPTED), drift),
            [("Integration", "acme_secret")],
        )

    async def test_an_encryption_that_also_shrinks_is_an_ordinary_retype(self):
        # Truncation is its own problem: `resolve` must ask for a hook, not encrypt and go.
        wide = {**CHAR, "max_length": 4096}
        self.assertFalse(is_encryption(wide, ENCRYPTED))
        self.assertFalse(is_encryption(ENCRYPTED, CHAR))
        self.assertFalse(is_encryption({**CHAR, "type": "Text"}, ENCRYPTED))

    async def test_release_check_accepts_only_an_encrypt_entry(self):
        released, current = _surface(CHAR), _surface(ENCRYPTED)
        self.assertTrue(uncovered_release_breaks(released, current, "acme", []))
        # A complex hook on the model says nothing about whether it encrypts.
        complex_only = [{"id": 1, "action": "complex", "model": "Integration",
                         "field": "acme_secret", "hook": "m:f", "fixture": "t.py"}]
        self.assertTrue(uncovered_release_breaks(released, current, "acme", complex_only))
        encrypt = [{"id": 1, "action": "encrypt", "model": "Integration", "field": "acme_secret"}]
        self.assertEqual(uncovered_release_breaks(released, current, "acme", encrypt), [])

    async def test_encrypt_is_a_deterministic_ledger_action(self):
        self.assertIn("encrypt", VALID_ACTIONS)
        self.assertNotIn("encrypt", FIXTURE_REQUIRED_ACTIONS)

    async def test_every_encrypt_entry_names_an_encrypted_field(self):
        """An `encrypt` entry on a field that is not `Encrypted` replays as a no-op — so a
        typo'd or stale one would leave the credential it meant plain text, silently."""
        import os

        from fullfinity.engine.schema_changes import load_ledger

        Module = get_model("Module")
        checked = 0
        for module in await Module.filter(state="Installed").all():
            if not module.path:
                continue
            for entry in load_ledger(os.path.abspath(module.path)):
                if entry.get("action") != "encrypt":
                    continue
                definition = self.env.model_cache.get(entry["model"])
                self.assertIsNotNone(definition, f"{module.identifier}: {entry}")
                self.assertIsInstance(
                    definition._fields.get(entry["field"]), Encrypted,
                    f"{module.identifier} id {entry['id']}: {entry['model']}.{entry['field']} "
                    f"is not an Encrypted field",
                )
                checked += 1
        self.assertGreaterEqual(checked, 2)  # core's own two, at the least


class EncryptStoredPlaintextTest(TestCase):
    async def _server(self, model):
        return await get_model(model).create(name=f"{model} fixture", server="mail.example.com")

    async def test_mail_server_passwords_are_encrypted_on_upgrade(self):
        entries = await self.assert_encrypts_plaintext("core", self._server)
        self.assertEqual(
            {(e["model"], e["field"]) for e in entries},
            {("IncomingMailServer", "password"), ("OutgoingMailServer", "password")},
        )

    async def test_unset_values_stay_unset_and_the_count_is_reported(self):
        Server = get_model("IncomingMailServer")
        table = quote_identifier(Server._table_name)
        blank = await self._server("IncomingMailServer")
        plain = await self._server("IncomingMailServer")
        await self.env.conn.execute(f"UPDATE {table} SET password = NULL WHERE id = $1", blank.id)
        await self.env.conn.execute(f"UPDATE {table} SET password = 'hunter2' WHERE id = $1", plain.id)

        encrypted = await encrypt_stored_plaintext(self.env, "IncomingMailServer", "password")

        self.assertGreaterEqual(encrypted, 1)
        rows = {
            r["id"]: r["password"]
            for r in await self.env.conn.fetch(
                f"SELECT id, password FROM {table} WHERE id = ANY($1)", [blank.id, plain.id]
            )
        }
        self.assertIsNone(rows[blank.id])
        self.assertEqual(Server._fields["password"].from_db_value(rows[plain.id]), "hunter2")
        self.assertEqual(
            await encrypt_stored_plaintext(self.env, "IncomingMailServer", "password"), 0
        )

    async def test_a_field_that_is_not_encrypted_is_never_touched(self):
        # A stale entry, or one whose field later stopped being Encrypted, must not turn a
        # readable value into ciphertext nothing decrypts.
        server = await self._server("IncomingMailServer")
        self.assertEqual(await encrypt_stored_plaintext(self.env, "IncomingMailServer", "server"), 0)
        self.assertEqual(await encrypt_stored_plaintext(self.env, "NoSuchModel", "password"), 0)
        stored = await self.env.conn.fetchval(
            f"SELECT server FROM {quote_identifier(get_model('IncomingMailServer')._table_name)} "
            f"WHERE id = $1",
            server.id,
        )
        self.assertEqual(stored, "mail.example.com")
