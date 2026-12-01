# SPDX-License-Identifier: Apache-2.0
"""The server's database list is read once and shared, not opened per request — and it lists
only Fullfinity's databases.

Every request that resolves a database asks for the list — each public 404 page and each
WebSocket handshake among them. It used to open a fresh connection POOL per call (ten
connections up front), so a bot requesting a few dozen missing files at once took Postgres past
max_connections and every page on the site answered 500 for minutes. Now a worker reads it over
one connection, concurrent askers share that read, and creating, cloning or dropping a database
makes every worker read it again.

Ownership by the configured role is not enough to make a database ours: on a machine where one
role owns every application's databases, the control panel and the database picker listed Odoo
databases beside Fullfinity's. A database is listed only when it also carries Fullfinity's
tables. Telling that means connecting to it, so the verdict is remembered per database: a
refreshed list costs one catalogue connection, not one per database.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k DatabaseListCached
"""
import asyncio

from fullfinity.engine.testing import TestCase


class _Catalogue:
    """A connection to `postgres`: lists the owned databases."""

    def __init__(self, names):
        self.names = names

    async def fetch(self, _sql, _user):
        await asyncio.sleep(0.01)          # long enough for concurrent askers to overlap
        return [{"oid": 1000 + i, "datname": name} for i, name in enumerate(self.names)]

    async def close(self):
        pass


class _Database:
    """A connection to one database: answers whether it has Fullfinity's tables."""

    def __init__(self, ours):
        self.ours = ours

    async def fetchval(self, _sql, timeout=None):
        return self.ours

    async def close(self):
        pass


class TestDatabaseListCached(TestCase):
    async def _with_fake_server(self, names, body, foreign=()):
        from fullfinity.engine import db

        opened = []

        async def connect(**kwargs):
            database = kwargs.get("database")
            opened.append(database)
            if database == "postgres":
                return _Catalogue(names)
            return _Database(database not in foreign)

        original = db.asyncpg.connect
        db.asyncpg.connect = connect
        db._signature_verdicts.clear()
        db.database_list_changed()
        try:
            await body(opened)
        finally:
            db.asyncpg.connect = original
            db._signature_verdicts.clear()
            db.database_list_changed()

    async def test_repeated_and_concurrent_lookups_share_one_read(self):
        from fullfinity.engine.db import cached_database_names

        async def body(opened):
            results = await asyncio.gather(*(cached_database_names() for _ in range(40)))
            results.append(await cached_database_names())
            # One catalogue read, and each database asked about once.
            self.assertEqual(sorted(opened), ["alpha", "beta", "postgres"],
                             "each lookup opened its own connections — a burst exhausts Postgres")
            self.assertTrue(all(r == ["alpha", "beta"] for r in results))

        await self._with_fake_server(["alpha", "beta"], body)

    async def test_another_applications_database_is_not_listed(self):
        from fullfinity.engine.db import cached_database_names

        async def body(opened):
            self.assertEqual(await cached_database_names(), ["alpha"])

        await self._with_fake_server(["alpha", "odoo_shop"], body, foreign={"odoo_shop"})

    async def test_creating_or_dropping_a_database_refreshes_the_list(self):
        from fullfinity.engine.db import cached_database_names, database_list_changed

        async def body(opened):
            await cached_database_names()
            database_list_changed()                 # what create/clone/drop call
            await cached_database_names()
            # Read twice; a database known to be ours is not asked again.
            self.assertEqual(opened.count("postgres"), 2)
            self.assertEqual(opened.count("alpha"), 1)

        await self._with_fake_server(["alpha"], body)

    async def test_a_foreign_verdict_is_asked_again_after_a_change(self):
        # A database caught mid-creation has no tables yet and looks foreign; the create that
        # finishes it calls database_list_changed, which must not leave it hidden.
        from fullfinity.engine.db import cached_database_names, database_list_changed

        async def body(opened):
            await cached_database_names()
            database_list_changed()
            await cached_database_names()
            self.assertEqual(opened.count("odoo_shop"), 2)

        await self._with_fake_server(["alpha", "odoo_shop"], body, foreign={"odoo_shop"})

    async def test_the_request_path_uses_the_cached_list(self):
        from fullfinity.engine.api.database import get_filtered_databases

        async def body(opened):
            for _ in range(5):
                await get_filtered_databases()
            self.assertEqual(opened.count("postgres"), 1)

        await self._with_fake_server(["alpha"], body)
