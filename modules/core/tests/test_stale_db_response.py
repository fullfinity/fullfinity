# SPDX-License-Identifier: Apache-2.0
"""Where a request goes when its `db` cookie names a database that no longer exists.

The default treats that as a mistake — pick another database. For a deployment whose databases
are EPHEMERAL (per-visitor demo clones), it is the normal end of a session, and the default sent
those visitors to a selector that `SHOW_DBS: false` answers with a 404. `STALE_DB_REDIRECT_URL`
names the page that explains what happened instead, and the same target rides along in the JSON
so background polls land where a navigation would.
"""
import json

from starlette.requests import Request

from unittest import mock

from fullfinity.engine import config as config_module
from fullfinity.engine import db as db_module
from fullfinity.engine.middleware import _stale_db_response
from fullfinity.engine.testing import TestCase


def _request(accept, cookies=""):
    headers = [(b"accept", accept.encode())]
    if cookies:
        headers.append((b"cookie", cookies.encode()))
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers,
                    "query_string": b""})


class TestStaleDbResponse(TestCase):
    def _with_config(self, **values):
        original = config_module.GLOBAL_CONFIG
        config_module.GLOBAL_CONFIG = dict(original or {})
        config_module.GLOBAL_CONFIG.update(values)
        self.addCleanup(lambda: setattr(config_module, "GLOBAL_CONFIG", original))

    async def test_configured_target_wins_for_a_navigation(self):
        self._with_config(STALE_DB_REDIRECT_URL="/demo/expired", DEFAULT_DB="demo_control")
        resp = await _stale_db_response(_request("text/html", "db=demo_dead"))
        self.assertEqual(303, resp.status_code)
        self.assertEqual("/demo/expired", resp.headers["location"])

    async def test_configured_target_rides_along_in_the_json(self):
        # The background polls must not go somewhere else than the navigation — that split is
        # what sent a visitor to a 404 selector while the page itself redirected sensibly.
        self._with_config(STALE_DB_REDIRECT_URL="/demo/expired", DEFAULT_DB="demo_control")
        resp = await _stale_db_response(_request("application/json", "db=demo_dead"))
        self.assertEqual(409, resp.status_code)
        body = json.loads(resp.body)
        self.assertEqual("DATABASE_NOT_FOUND", body["code"])
        self.assertEqual("/demo/expired", body["redirect"])

    async def test_unset_keeps_the_default_behaviour(self):
        # A stale COOKIE with a fallback database configured resolves at `/`.
        self._with_config(STALE_DB_REDIRECT_URL=None, DEFAULT_DB="main")
        resp = await _stale_db_response(_request("text/html", "db=gone"))
        self.assertEqual("/", resp.headers["location"])

    def _serving(self, *names):
        """The databases the server lists, for the deployment's own answer."""
        async def listed(hostname=None):
            return list(names)
        patcher = mock.patch("fullfinity.engine.api.database.get_filtered_databases", listed)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_unset_and_no_default_offers_the_selector(self):
        # Several databases and no default: the server cannot decide, so the visitor chooses.
        self._with_config(STALE_DB_REDIRECT_URL=None, DEFAULT_DB=None)
        self._serving("shop_a", "shop_b")
        resp = await _stale_db_response(_request("text/html", "db=gone"))
        self.assertEqual("/web/database-selector", resp.headers["location"])

    async def test_a_server_with_one_database_resolves_at_the_root(self):
        # No DEFAULT_DB, one database left. It used to send the visitor to a selector listing
        # that single database, while every public page resolves it without asking.
        self._with_config(STALE_DB_REDIRECT_URL=None, DEFAULT_DB=None)
        self._serving("shop")
        resp = await _stale_db_response(_request("text/html", "db=gone"))
        self.assertEqual("/", resp.headers["location"])

    async def test_a_default_that_is_itself_gone_offers_the_selector(self):
        # `/` would resolve the dead default and bounce straight back here.
        self._with_config(STALE_DB_REDIRECT_URL=None, DEFAULT_DB="gone")
        resp = await _stale_db_response(_request("text/html", "db=gone"), "gone")
        self.assertEqual("/web/database-selector", resp.headers["location"])

    async def test_the_dead_cookie_is_always_cleared(self):
        # Without this the browser resends the dead name on every poll and each one reconnects
        # to a missing database — an endless loop, logged as a FATAL by Postgres each time.
        for accept in ("text/html", "application/json"):
            self._with_config(STALE_DB_REDIRECT_URL="/demo/expired")
            resp = await _stale_db_response(_request(accept, "db=gone"))
            self.assertIn("db=", resp.headers["set-cookie"])
            self.assertIn("Max-Age=0", resp.headers["set-cookie"])


class TestStaleDbScope(TestCase):
    """Whose session an ended database is allowed to end.

    A tab carries its own database in `X-DB-NAME`; cookies belong to the whole origin. So a
    background poll from a tab whose database was dropped used to clear `db` and both tokens for
    every other tab — signing the user out of a live session, in the window they were using, for
    a database that was never the one that went away. A demo hands out one database per visit, so
    with a few tabs open that is the normal way this fires, not an edge case.
    """

    def _with_config(self, **values):
        original = config_module.GLOBAL_CONFIG
        config_module.GLOBAL_CONFIG = dict(original or {})
        config_module.GLOBAL_CONFIG.update(values)
        self.addCleanup(lambda: setattr(config_module, "GLOBAL_CONFIG", original))

    def _cleared(self, resp):
        return {c.split("=")[0].strip() for c in resp.headers.getlist("set-cookie")
                if "Max-Age=0" in c or "expires=Thu, 01 Jan 1970" in c.lower()}

    async def test_the_cookies_own_database_ends_the_session(self):
        self._with_config(STALE_DB_REDIRECT_URL="/demo/expired")
        resp = await _stale_db_response(_request("text/html", "db=demo_dead"), "demo_dead")
        self.assertEqual({"db", "access_token", "refresh_token"}, self._cleared(resp))

    async def test_another_tabs_dead_database_leaves_the_session_alone(self):
        # The live session in the cookie belongs to a different database. This request is still
        # told its own database is gone — it just does not take everyone else down with it.
        self._with_config(STALE_DB_REDIRECT_URL="/demo/expired")
        resp = await _stale_db_response(_request("application/json", "db=demo_live"), "demo_dead")
        self.assertEqual(409, resp.status_code)
        self.assertEqual(set(), self._cleared(resp))

    async def test_an_unnamed_database_still_clears(self):
        # Callers that cannot say which database went away keep the old behaviour.
        resp = await _stale_db_response(_request("text/html", "db=demo_dead"))
        self.assertEqual({"db", "access_token", "refresh_token"}, self._cleared(resp))


class TestDatabaseExists(TestCase):
    """Answering "is this database there?" from the CATALOG, before anything opens a pool.

    Finding out by connecting does not fail fast. Connections go through a pooler, and a pooler
    asked for a database that is gone sits out its own timeout rather than refusing — measured
    at 18-30 seconds per request against a dropped demo session, with a worker held for every
    one of them. One ended session's leftover browser tabs was enough to occupy them all.
    """

    async def setUp(self):
        await super().setUp()
        db_module._absent_dbs.clear()
        self.addCleanup(db_module._absent_dbs.clear)

    async def test_a_remembered_absence_answers_without_connecting(self):
        db_module._remember_absent("demo_gone")

        def refuse(*a, **k):
            raise AssertionError("asked the catalog for an answer it already had")

        with mock.patch.object(db_module.asyncpg, "connect", refuse):
            self.assertFalse(await db_module.DatabaseManager().database_exists("demo_gone"))

    async def test_an_unreachable_postgres_reports_the_database_as_still_there(self):
        # Fail OPEN. "Gone" would clear a live cookie and sign the user out of a database that
        # is fine — an outage must never read as a deletion.
        async def unreachable(*a, **k):
            raise OSError("connection refused")

        with mock.patch.object(db_module.asyncpg, "connect", unreachable):
            self.assertTrue(await db_module.DatabaseManager().database_exists("anything"))
        self.assertNotIn("anything", db_module._absent_dbs)

    async def test_a_catalog_that_never_answers_times_out_and_fails_open(self):
        import asyncio

        async def never(*a, **k):
            await asyncio.sleep(30)

        with mock.patch.object(db_module, "_CATALOG_CHECK_TIMEOUT", 0.01):
            with mock.patch.object(db_module.asyncpg, "connect", never):
                self.assertTrue(await db_module.DatabaseManager().database_exists("slow"))

    async def test_the_cache_is_bounded(self):
        # The key is a database name off a request COOKIE, so how many distinct values arrive
        # is decided by the caller. Without a ceiling this grows for as long as one keeps asking.
        for i in range(db_module._ABSENT_CACHE_MAX * 4):
            db_module._remember_absent(f"demo_{i:08x}")
        self.assertLessEqual(len(db_module._absent_dbs), db_module._ABSENT_CACHE_MAX)
        # The most recent answer is the one worth keeping.
        self.assertIn(f"demo_{db_module._ABSENT_CACHE_MAX * 4 - 1:08x}", db_module._absent_dbs)

    async def test_creating_a_database_forgets_that_it_was_absent(self):
        # Provisioning a name that was reported gone must serve it immediately, not keep
        # refusing it for the rest of the cache's life. create_database is idempotent, so
        # calling it for the database this test already runs against creates nothing.
        name = self.env.db_name
        db_module._remember_absent(name)
        await db_module.DatabaseManager().create_database(name)
        self.assertNotIn(name, db_module._absent_dbs)
