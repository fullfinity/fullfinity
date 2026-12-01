# SPDX-License-Identifier: Apache-2.0
"""The job scheduler touches only this deployment's databases — never another application's.

It used to list EVERY database on the server and connect to each one on every sweep to look
for its job table. On a Postgres shared with other applications that put two Fullfinity
deployments' connections inside all 39 databases on the server, every other customer's
included, probed again on every sweep forever: a database without the table was never
remembered as not ours. Nothing errored — the probe found nothing, each time, silently.

"Ours" has one answer (`owned_database_names`): owned by DB_USERNAME, which is how every
database Fullfinity creates is created. The database picker uses the same answer.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_scheduler_only_touches
"""

from unittest import mock

import asyncpg

from fullfinity.engine.config import get_config
from fullfinity.engine.testing import TestCase


def _admin_connect():
    return asyncpg.connect(
        user=get_config("DB_USERNAME"), password=get_config("DB_PASSWORD"),
        host=get_config("DB_HOST"), port=get_config("DB_PORT"), database="postgres",
    )


class TestOwnedDatabases(TestCase):
    async def test_the_answer_is_every_database_we_own_and_nothing_else(self):
        """Against the live catalog: what the helper returns is exactly the databases owned
        by DB_USERNAME — compared with an independent query, so the helper's own SQL is not
        what decides the test."""
        from fullfinity.engine.db import owned_database_names

        conn = await _admin_connect()
        try:
            got = await owned_database_names(conn)
            rows = await conn.fetch(
                "SELECT d.datname, r.rolname FROM pg_database d JOIN pg_roles r ON r.oid = d.datdba "
                "WHERE NOT d.datistemplate AND d.datname <> 'postgres'")
        finally:
            await conn.close()

        me = get_config("DB_USERNAME")
        self.assertEqual(sorted(got), sorted(r["datname"] for r in rows if r["rolname"] == me))
        self.assertIn(self.env.db_name, got, "the database these tests run in is ours and was not listed")
        self.assertNotIn("postgres", got)

    async def test_the_scheduler_probes_only_what_that_answer_names(self):
        """The sweep itself: given a server holding our database and two that are not, it
        connects to ours and never to theirs."""
        from fullfinity.engine import scheduler

        ours = "acme_live"

        class FakeConn:
            async def fetch(self, sql, *args):
                # The catalog on a shared server. Only the query that filters by owner may
                # reduce this to our own database.
                everyone = [("acme_live", get_config("DB_USERNAME")),
                            ("another_customer", "odoo14_web"), ("snapbucket", "snapbucket")]
                if "pg_get_userbyid(d.datdba) = $1" in sql:
                    return [{"datname": n} for n, owner in everyone if owner == args[0]]
                return [{"datname": n} for n, _ in everyone]

            async def close(self):
                pass

        async def fake_connect(**kwargs):
            return FakeConn()

        probed = []

        async def fake_check(db_name):
            probed.append(db_name)
            return False

        from fullfinity.engine import config

        # Ownership alone, not DB_FILTER (which narrows the sweep too, and is set in a local
        # config): with no filter, every OWNED database is swept and nothing else.
        with mock.patch.dict(config.GLOBAL_CONFIG, {"DB_FILTER": None}), \
                mock.patch.object(scheduler.asyncpg, "connect", fake_connect), \
                mock.patch.object(scheduler, "_check_cronjob_table", fake_check), \
                mock.patch.object(scheduler, "_checked_databases", set()), \
                mock.patch.object(scheduler, "_not_ready_backoff", {}):
            await scheduler._poll_databases()

        self.assertEqual(probed, [ours],
                         "the scheduler connected to databases this deployment does not own")


class TestNewDatabasesAreOwnerOnly(TestCase):
    """Postgres lets EVERY role connect to a new database until that is revoked. On a server
    shared with other applications that left each new trial database open to all of them."""

    async def _public_can_connect(self, conn, name):
        return await conn.fetchval(
            "SELECT has_database_privilege('public', $1, 'CONNECT')", name)

    async def test_created_and_cloned_databases_admit_only_their_owner(self):
        import uuid

        from fullfinity.engine.db import DatabaseManager

        base = f"dev_scratch_owner_{uuid.uuid4().hex[:8]}"
        clone = base + "_clone"
        manager = DatabaseManager()
        conn = await _admin_connect()
        try:
            await manager.create_database(base)
            await manager.clone_database(base, clone)
            for name in (base, clone):
                self.assertFalse(await self._public_can_connect(conn, name),
                                 f"{name}: every role on the server may connect to it")
                self.assertTrue(await conn.fetchval(
                    "SELECT has_database_privilege(current_user, $1, 'CONNECT')", name),
                    f"{name}: its owner can no longer connect")
        finally:
            for name in (clone, base):
                await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            await conn.close()
