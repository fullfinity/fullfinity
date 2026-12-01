# SPDX-License-Identifier: Apache-2.0
"""Guard: a boolean is true or false, and its column cannot hold anything else.

A boolean has exactly two values, so NULL is a third state the type does not have. It never
meant "unknown" anywhere — nothing read it as such — while it did let a column holding an
access decision be neither granted nor denied, which is why the ACL fast path had to
`COALESCE(perm, false)` on every permission check.

It got in one way: `ADD COLUMN` on a populated table with no default to backfill from. The
ORM then hid it — `to_db_value` coerces None to False on write and `from_db_value` coerces it
back on read — so the rows were invisible to the application while staying real to raw SQL,
aggregates, reports and those ACL queries. That is the combination this pins: the declaration
side (every boolean has a default), and the storage side (the column forbids NULL, and a
legacy nullable one is converged on upgrade).

Run with:
    ./fullfinity-server -c config.yaml test --module core -k boolean
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.db import _is_not_null_by_type
from fullfinity.engine.fields import Boolean
from fullfinity.engine.testing import TestCase


class TestBooleanHasNoThirdState(TestCase):
    def test_declaring_a_boolean_without_a_default_gets_false(self):
        """So the column always has something to hold, and something to backfill from."""
        self.assertEqual(Boolean().default, False)
        self.assertEqual(Boolean(description="Explicit").default, False)
        # An explicit default still wins.
        self.assertEqual(Boolean(default=True).default, True)

    def test_a_declared_default_is_what_makes_the_backfill_possible(self):
        """`has_default` is what routes a new column through add-nullable → fill → constrain."""
        self.assertIsNotNone(Boolean().default)

    def test_only_stored_booleans_are_constrained(self):
        """A non-stored boolean has no column, so there is nothing to forbid NULL on."""
        self.assertTrue(_is_not_null_by_type({"type": "Boolean", "store": True}))
        self.assertFalse(_is_not_null_by_type({"type": "Boolean", "store": False}))
        self.assertFalse(_is_not_null_by_type({"type": "Char", "store": True}))

    async def test_a_stored_record_holds_false_not_null(self):
        """Read back through raw SQL, which is what the ORM's coercion used to hide.

        `SysUser.totp_enabled` is the case in miniature: a boolean declared with no default,
        on a core table, which held NULL on 1 of 5 rows in a real database.
        """
        env = env_ctx.get()
        admin = await self.ensure_admin_user()
        stored = await env.conn.fetchval("SELECT totp_enabled FROM sysuser WHERE id = $1", admin.id)
        # assertEqual, not assertFalse: None is falsy too, and telling them apart is the point.
        self.assertEqual(stored, False, "an unset boolean must store false, never NULL")
        self.assertIsNotNone(stored)

    async def test_a_legacy_nullable_column_is_backfilled_and_constrained(self):
        """The upgrade path for databases that already hold NULLs.

        Recreates the exact legacy shape — a nullable boolean column with a NULL row — and
        runs the convergence step against it, then asserts both halves: the value is false
        and the column no longer permits NULL.
        """
        env = env_ctx.get()
        admin = await self.ensure_admin_user()

        # Put the column back the way an older database has it, and plant a NULL.
        await self.execute_ddl(
            "ALTER TABLE sysuser ALTER COLUMN totp_enabled DROP DEFAULT, "
            "ALTER COLUMN totp_enabled DROP NOT NULL"
        )
        await env.conn.execute("UPDATE sysuser SET totp_enabled = NULL WHERE id = $1", admin.id)
        self.assertIsNone(
            await env.conn.fetchval("SELECT totp_enabled FROM sysuser WHERE id = $1", admin.id),
            "fixture must actually hold a NULL, or the test proves nothing",
        )

        await env.db_manager._converge_not_null_by_value(env, self._sysuser_registry())

        converged = await env.conn.fetchval(
            "SELECT totp_enabled FROM sysuser WHERE id = $1", admin.id
        )
        self.assertEqual(converged, False, "the NULL must be backfilled to false")
        self.assertIsNotNone(converged)
        is_nullable = await env.conn.fetchval(
            """
            SELECT is_nullable FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'sysuser'
              AND column_name = 'totp_enabled'
            """
        )
        self.assertEqual(is_nullable, "NO", "and the column must stop accepting NULL")

    def _sysuser_registry(self):
        return {
            "SysUser": {
                "_table_name": "sysuser",
                "fields": {"totp_enabled": {"type": "Boolean", "store": True}},
            }
        }

    async def test_convergence_is_idempotent(self):
        """It runs on every upgrade, so a second pass must be a no-op, not an error."""
        env = env_ctx.get()
        await env.db_manager._converge_not_null_by_value(env, self._sysuser_registry())
        await env.db_manager._converge_not_null_by_value(env, self._sysuser_registry())
