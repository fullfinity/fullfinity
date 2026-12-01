# SPDX-License-Identifier: Apache-2.0
"""A unique field has ONE index — its constraint's — not a plain one beside it.

`unique=True, index=True` used to produce both the UNIQUE constraint (itself a btree) and an
`idx_<table>_<field>`. The base `identifier` is declared that way on every model, so every
table maintained a duplicate on every write: 25% of a 200-row UPDATE, measured against the
same table without it. Nothing failed, so nothing surfaced it.

Pins: a fresh install creates no duplicate; core ledger entry 43 drops one an older database
holds (this file is that entry's fixture); and the constraint survives, so lookups by the
field keep their index.

Run: ./fullfinity-server -c config.yaml test --module core -k UniqueFieldSingleIndex
"""

from fullfinity.engine.context import env_ctx
from fullfinity.engine.db import _wants_plain_index
from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.migrations import drop_unique_duplicate_indexes


class UniqueFieldSingleIndexTest(TestCase):
    async def _indexes(self, pattern):
        rows = await env_ctx.get().conn.fetch(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND indexname LIKE $1",
            pattern,
        )
        return {r["indexname"] for r in rows}

    def test_a_unique_field_asks_for_no_plain_index(self):
        self.assertFalse(_wants_plain_index({"index": True, "unique": True}))
        self.assertTrue(_wants_plain_index({"index": True}))
        self.assertFalse(_wants_plain_index({"unique": True}))

    async def test_a_fresh_install_has_no_duplicate_index(self):
        """Every unique+index field of every installed model — derived from the declarations,
        not matched by name (`idx_message_tracking_identifier` is a real, non-unique index)."""
        env = env_ctx.get()
        would_duplicate = sorted(
            f"idx_{model['_table_name']}_{name}"
            for model in env.model_registry.values()
            if model.get("_table_name")
            for name, field in (model.get("fields") or {}).items()
            if field.get("unique") and field.get("index")
        )
        self.assertTrue(would_duplicate, "no unique+index field found — this test checks nothing")
        rows = await env.conn.fetch(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND indexname = ANY($1::text[])",
            would_duplicate,
        )
        duplicates = sorted(r["indexname"] for r in rows)
        self.assertFalse(
            duplicates,
            f"{len(duplicates)} plain index(es) beside a unique constraint, e.g. {duplicates[:3]}",
        )

    async def test_the_ledger_hook_drops_an_existing_duplicate_and_keeps_the_constraint(self):
        env = env_ctx.get()
        await self.execute_ddl('CREATE INDEX IF NOT EXISTS "idx_contact_identifier" ON "contact" ("identifier")')
        self.assertIn("idx_contact_identifier", await self._indexes("idx_contact_identifier"))

        await drop_unique_duplicate_indexes(env)

        self.assertFalse(await self._indexes("idx_contact_identifier"), "the duplicate survived the hook")
        self.assertIn(
            "contact_identifier_key", await self._indexes("contact_identifier_key"),
            "the unique constraint's own index must stay — it is what lookups by identifier use",
        )
