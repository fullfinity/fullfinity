# SPDX-License-Identifier: Apache-2.0
"""Guard: DDL sheds the cached prepared-statement plans it just invalidated.

asyncpg prepares every query and caches the plan per connection. Postgres invalidates a plan
whose table changed shape, and reports that on the NEXT execution of the same query text as
`InvalidCachedStatementError`. asyncpg recovers from that by itself — but only when no
transaction is open, because re-preparing needs a healthy session. A module install/upgrade
runs all of its DDL inside ONE transaction, so there the error is terminal: it poisons the
transaction and rolls the whole install back.

That shipped. Installing any integration whose module contributes columns to `Integration`
(most of them do) ran the integration-catalog sync twice in one install transaction — once
before the migration, once after — with byte-identical UPDATE text. The second run reused the
plan prepared against the pre-migration table and the install died with "cached statement plan
is invalid", from the UI and from the CLI alike.

Pinned here at the choke point rather than at the install: any DDL path that goes through
`execute_ddl` is safe, whatever it is altering.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k statement_cache
"""

import asyncpg

from fullfinity.engine.context import env_ctx
from fullfinity.engine.db import DatabaseManager, invalidate_statement_cache
from fullfinity.engine.testing import TestCase


class TestDdlInvalidatesStatementCache(TestCase):
    async def _make_table(self, conn, name):
        await conn.execute(f"CREATE TEMP TABLE {name} (id serial PRIMARY KEY, label text)")
        await conn.execute(f"INSERT INTO {name} (label) VALUES ('a')")

    async def test_execute_ddl_lets_an_earlier_query_run_again_after_the_schema_moves(self):
        """The reported failure, reduced: same query text either side of an ALTER, one txn."""
        conn = env_ctx.get().conn
        await self._make_table(conn, "cache_probe_ok")

        query = "SELECT * FROM cache_probe_ok WHERE id = $1"
        await conn.fetch(query, 1)  # prepares and caches the plan

        await DatabaseManager().execute_ddl(conn, "ALTER TABLE cache_probe_ok ADD COLUMN extra text")

        rows = await conn.fetch(query, 1)  # same text — must not raise
        self.assertEqual(len(rows), 1)
        self.assertIn("extra", rows[0].keys())

    async def test_the_same_alter_without_the_invalidation_is_fatal_in_a_transaction(self):
        """Why the invalidation is load-bearing: raw DDL leaves the stale plan in place, and
        inside the surrounding transaction asyncpg cannot re-prepare its way out."""
        conn = env_ctx.get().conn
        await self._make_table(conn, "cache_probe_raw")

        query = "SELECT * FROM cache_probe_raw WHERE id = $1"
        await conn.fetch(query, 1)

        # Raw execute — deliberately bypassing execute_ddl, which is what the ledger replay and
        # the uninstall drops do (they call invalidate_statement_cache themselves instead).
        await conn.execute("ALTER TABLE cache_probe_raw ADD COLUMN extra text")

        # A savepoint keeps the failure from aborting the test's own transaction.
        await conn.execute("SAVEPOINT stale_plan")
        with self.assertRaises(asyncpg.exceptions.InvalidCachedStatementError):
            await conn.fetch(query, 1)
        await conn.execute("ROLLBACK TO SAVEPOINT stale_plan")

        # …and calling the invalidation by hand is the cure.
        await invalidate_statement_cache(conn)
        rows = await conn.fetch(query, 1)
        self.assertEqual(len(rows), 1)
