# SPDX-License-Identifier: Apache-2.0
"""`savepoint()` keeps its promise when no transaction is open.

A module install's data load runs statement by statement, with no transaction around it. There
`SAVEPOINT` is refused by Postgres ("can only be used in transaction blocks"), and the caller's
own `except` — the very isolation the savepoint was there to provide — swallowed that error. So
work wrapped in a savepoint for safety (a commission, a licence) silently did not happen at all
while demo data loaded. Outside a transaction the block is now its own transaction.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_savepoint_outside
"""

import asyncpg

from fullfinity.engine.config import get_config
from fullfinity.engine.savepoint import savepoint
from fullfinity.engine.testing import TestCase


class TestSavepointWithoutTransaction(TestCase):
    async def _bare_connection(self):
        # A connection in autocommit mode, as an install's data load has: no BEGIN around it.
        conn = await asyncpg.connect(
            user=get_config("DB_USERNAME"), password=get_config("DB_PASSWORD"),
            host=get_config("DB_HOST"), port=get_config("DB_PORT"), database=self.env.db_name,
        )
        await conn.execute("CREATE TEMP TABLE sp_probe (n int)")
        return conn

    async def _run_on(self, conn, fail):
        """Run one savepoint block on `conn` in place of the test's own connection."""
        real = self.env.conn
        self.env.conn = conn
        try:
            async with savepoint():
                await conn.execute("INSERT INTO sp_probe VALUES (1)")
                if fail:
                    raise RuntimeError("the block failed")
        finally:
            self.env.conn = real

    async def test_a_completed_block_lands(self):
        conn = await self._bare_connection()
        try:
            self.assertFalse(conn.is_in_transaction())
            await self._run_on(conn, fail=False)
            self.assertFalse(conn.is_in_transaction(), "the block left a transaction open")
            self.assertEqual(await conn.fetchval("SELECT count(*) FROM sp_probe"), 1)
        finally:
            await conn.close()

    async def test_a_failed_block_leaves_nothing(self):
        conn = await self._bare_connection()
        try:
            with self.assertRaises(RuntimeError):  # the block's own error — not a SAVEPOINT error
                await self._run_on(conn, fail=True)
            self.assertFalse(conn.is_in_transaction())
            self.assertEqual(await conn.fetchval("SELECT count(*) FROM sp_probe"), 0)
        finally:
            await conn.close()
