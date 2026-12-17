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

"Not ours" is remembered per VERSION of the list, in every worker. A server with two workers
hid a database the customer had just created: one worker listed databases while it was being
built, judged it foreign, and kept that for ten minutes, because only the worker that created it
forgot its verdicts. Requests landing on the other worker bounced a signed-in user to "Select a
database". A database with no tables yet is not judged at all, and create/restore announce the
change again once the database is ready.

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
    """A connection to one database: answers whether it has Fullfinity's tables — True, False
    (another application's tables), or None (no tables at all yet)."""

    def __init__(self, ours):
        self.ours = ours

    async def fetchval(self, _sql, timeout=None):
        return self.ours

    async def close(self):
        pass


class TestDatabaseListCached(TestCase):
    async def _with_fake_server(self, names, body, foreign=(), states=None):
        """`states` (name -> True/False/None), when given, is read at each connection, so a
        test can change what a database looks like part-way through."""
        from fullfinity.engine import db

        opened = []

        async def connect(**kwargs):
            database = kwargs.get("database")
            opened.append(database)
            if database == "postgres":
                return _Catalogue(names)
            if states is not None and database in states:
                return _Database(states[database])
            return _Database(database not in foreign)

        original = db.asyncpg.connect
        db.asyncpg.connect = connect
        db._fullfinity_oids.clear()
        db.database_list_changed()
        try:
            await body(opened)
        finally:
            db.asyncpg.connect = original
            db._fullfinity_oids.clear()
            db.database_list_changed()

    @staticmethod
    def _as_worker(cache):
        """Run the database-list code as a worker holding `cache` — a second worker process is
        a second `VersionedCache` on the same shared version counter."""
        import contextlib

        from fullfinity.engine import ormcache

        @contextlib.contextmanager
        def worker():
            original = ormcache.database_list_cache
            ormcache.database_list_cache = cache
            cache._last_sync.clear()        # see the shared version now, not 100ms from now
            try:
                yield
            finally:
                ormcache.database_list_cache = original

        return worker()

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

    async def test_a_database_judged_mid_build_is_listed_once_the_change_is_announced(self):
        """A pool node's second workspace, looked at while its tables were being made, was
        remembered as "not ours" for ten minutes (journey run 49584057932)."""
        from fullfinity.engine.db import cached_database_names, database_list_changed

        states = {"alpha": False}                 # some tables, not yet Fullfinity's

        async def body(opened):
            self.assertEqual(await cached_database_names(), [])
            states["alpha"] = True                  # its tables are all made now
            database_list_changed()                 # what the pool address announces
            self.assertEqual(await cached_database_names(), ["alpha"])

        await self._with_fake_server(["alpha"], body, states=states)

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

    async def test_a_foreign_verdict_from_mid_build_is_dropped_in_another_worker(self):
        # Worker B lists databases while `fresh` is half-built (it has tables, not yet all of
        # Fullfinity's) and judges it foreign. Worker A finishes it and announces the change.
        # B must ask again — the verdict lived in B, and only the shared version reaches B.
        from fullfinity.engine.db import _DATABASE_LIST_KEY, cached_database_names
        from fullfinity.engine.ormcache import VersionedCache

        worker_a = VersionedCache("database_list_cache")
        worker_b = VersionedCache("database_list_cache")
        states = {"fresh": False}

        async def body(opened):
            with self._as_worker(worker_b):
                self.assertEqual(await cached_database_names(), ["alpha"])
            states["fresh"] = True
            # Worker A's `database_list_changed` reaches B's process only as the shared
            # version bump — nothing it does to its own memory is seen there.
            worker_a.invalidate(_DATABASE_LIST_KEY)
            with self._as_worker(worker_b):
                self.assertEqual(
                    await cached_database_names(), ["alpha", "fresh"],
                    "a worker kept its 'not ours' verdict after another worker announced the "
                    "change — the database stays hidden there for ten minutes",
                )

        await self._with_fake_server(["alpha", "fresh"], body, states=states)

    async def test_a_database_with_no_tables_is_not_judged(self):
        # An empty database is what one being created looks like before its schema exists:
        # left out for now, but asked again next time — never remembered as foreign.
        from fullfinity.engine.db import _carries_fullfinity_tables

        states = {"fresh": None}

        async def body(opened):
            self.assertFalse(await _carries_fullfinity_tables("fresh", 2001))
            self.assertFalse(await _carries_fullfinity_tables("fresh", 2001))
            self.assertEqual(opened.count("fresh"), 2, "an empty database's verdict was cached")
            states["fresh"] = True
            self.assertTrue(await _carries_fullfinity_tables("fresh", 2001))

        await self._with_fake_server([], body, states=states)

    async def test_a_created_database_is_listed_by_every_worker_once_ready(self):
        # The whole of create_database: CREATE (announced while empty), then the build, during
        # which another worker lists databases and judges the half-built database foreign.
        # Once create_database returns, that worker must list it.
        from fullfinity.engine.api import database as db_api
        from fullfinity.engine.db import (
            DatabaseManager, cached_database_names, database_list_changed,
        )
        from fullfinity.engine.ormcache import VersionedCache

        worker_a = VersionedCache("database_list_cache")
        worker_b = VersionedCache("database_list_cache")
        states = {"fresh": None}

        async def create(_self, _name):
            database_list_changed()         # what DatabaseManager.create_database does
            return True

        async def initialise(*_args, **_kwargs):
            states["fresh"] = False         # tables arriving, not yet all of them
            with self._as_worker(worker_b):
                self.assertEqual(await cached_database_names(), ["alpha"])
            states["fresh"] = True          # the build committed

        async def body(opened):
            original_create = DatabaseManager.create_database
            original_initialise = db_api._initialise_database
            DatabaseManager.create_database = create
            db_api._initialise_database = initialise
            try:
                with self._as_worker(worker_a):
                    await db_api.create_database("fresh")
            finally:
                DatabaseManager.create_database = original_create
                db_api._initialise_database = original_initialise
            with self._as_worker(worker_b):
                self.assertEqual(
                    await cached_database_names(), ["alpha", "fresh"],
                    "a verdict formed while the database was being built hid it after "
                    "create_database finished",
                )

        await self._with_fake_server(["alpha", "fresh"], body, states=states)
