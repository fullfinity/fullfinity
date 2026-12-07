# SPDX-License-Identifier: Apache-2.0
"""A signed-in user's row is reused between requests only while nothing could have changed it.

Each authenticated request used to read the user's row. A worker now keeps it and reuses it —
which is only safe if every change to a user is seen on the very next request, on every worker,
whichever way it was written. Each `_request()` below is a real transaction that COMMITS, as a
request's does, so what one leaves behind is what the next one reads.

Pinned:
* a row is reused by a request that follows one that changed nothing;
* a change written by the ORM, and one written with raw SQL, are both seen on the next request —
  an archived user included, which is what refuses their session;
* a module install (the model version) drops the kept row;
* nothing a request does to its `env.user` reaches the next request's;
* an old row is read again after `_SESSION_USER_MAX_AGE_S`, and `forget_db` drops them all.

Run: ./fullfinity-server -c config.yaml test --module core -k session_user_rows
"""

from contextlib import asynccontextmanager

from fullfinity.engine import cache_version, middleware
from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.db import DatabaseManager
from fullfinity.engine.testing import TestCase


class SessionUserRowsTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.db = env_ctx.get().db_name
        cache_version.forget_db(self.db)
        async with self._request() as env:
            self.table = env("User")._table_name
            row = await env.conn.fetchrow(
                f"SELECT id, name, active FROM {self.table} WHERE active ORDER BY id LIMIT 1"
            )
        self.user_id, self.name, self.active = row["id"], row["name"], row["active"]

    async def tearDown(self):
        async with self._request() as env:
            await env.conn.execute(
                f"UPDATE {self.table} SET name = $1, active = $2 WHERE id = $3",
                self.name, self.active, self.user_id,
            )
        cache_version.forget_db(self.db)
        await super().tearDown()

    @asynccontextmanager
    async def _request(self):
        """One request's transaction: its own connection, committed at the end."""
        async with DatabaseManager().transaction(self.db, None):
            with elevate():
                yield env_ctx.get()

    def _kept(self):
        return cache_version.session_user_rows.get(self.db, {}).get(self.user_id)

    async def _load(self):
        async with self._request():
            user = await middleware._load_session_user(self.user_id)
            return user.name, user.active, user

    async def test_a_quiet_request_reuses_the_row(self):
        await self._load()
        entry = self._kept()
        self.assertIsNotNone(entry)
        async with self._request():
            pass  # a request that writes no user
        await self._load()
        self.assertIs(self._kept(), entry, "the row was read again though nothing changed")

    async def test_an_orm_write_is_seen_on_the_next_request(self):
        await self._load()
        async with self._request():
            user = await get_model("User").filter(id=self.user_id).include_archived().first()
            await user.update(name="Renamed Through The ORM")
        name, _, _ = await self._load()
        self.assertEqual(name, "Renamed Through The ORM")

    async def test_raw_sql_and_archiving_are_seen_on_the_next_request(self):
        await self._load()
        async with self._request() as env:
            await env.conn.execute(
                f"UPDATE {self.table} SET name = 'Renamed With SQL', active = false WHERE id = $1",
                self.user_id,
            )
        name, active, _ = await self._load()
        self.assertEqual((name, active), ("Renamed With SQL", False))

    async def test_a_module_install_drops_the_row(self):
        await self._load()
        entry = self._kept()
        async with self._request() as env:
            await cache_version.bump_version(env.conn, cache_version.MODEL_CACHE_VERSION)
        async with self._request() as env:
            self.assertNotEqual(env.session_user_key, entry[0])

    async def test_one_requests_changes_do_not_reach_the_next(self):
        _, _, first = await self._load()
        first.name = "Changed In Memory Only"
        name, _, second = await self._load()
        self.assertEqual(name, self.name)
        self.assertIsNot(first, second)

    async def test_an_old_row_is_read_again(self):
        await self._load()
        key, _, row = self._kept()
        cache_version.session_user_rows[self.db][self.user_id] = (key, 0.0, row)
        await self._load()
        self.assertGreater(self._kept()[1], 0.0)

    async def test_forgetting_the_database_drops_its_rows(self):
        await self._load()
        cache_version.forget_db(self.db)
        self.assertIsNone(self._kept())
