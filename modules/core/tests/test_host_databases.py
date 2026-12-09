# SPDX-License-Identifier: Apache-2.0
"""A host tied to a database by HOST_DATABASES serves that database, and only that one.

One server can hold several businesses' databases. A visitor to one business's domain carries no
`db` cookie, so before this they landed on the database selector (or a 404 with it switched off):
nothing said which database a HOST serves, except a DB_FILTER regex that only works when the
database is named after the host. The tie is one answer, asked by every path that resolves a
database — the request middleware, the page resolver, the app shell, the WebSocket and the
selector's list — so none of them can disagree about it.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k HostDatabases
"""
from types import SimpleNamespace
from unittest import mock

from starlette.requests import Request

from fullfinity.engine import config as config_module
from fullfinity.engine.api import database as database_module
from fullfinity.engine.api.auth import resolve_auth_session, store_auth_session
from fullfinity.engine.api.database import (
    databases_for_host,
    host_database,
    host_databases,
    resolve_deployment_db,
)
from fullfinity.engine.middleware import RequestMiddleware, _host_serves, _stale_db_response
from fullfinity.engine.testing import TestCase
from fullfinity.engine.valkey import get_valkey


def _request(host, cookies="", accept="text/html", headers=()):
    raw = [(b"host", host.encode()), (b"accept", accept.encode())]
    if cookies:
        raw.append((b"cookie", cookies.encode()))
    raw += [(k.lower().encode(), v.encode()) for k, v in headers]
    return Request({"type": "http", "method": "GET", "path": "/", "query_string": b"",
                    "headers": raw})


class TestHostDatabases(TestCase):
    def _with_config(self, **values):
        original = config_module.GLOBAL_CONFIG
        config_module.GLOBAL_CONFIG = dict(original or {})
        config_module.GLOBAL_CONFIG.update(values)
        self.addCleanup(lambda: setattr(config_module, "GLOBAL_CONFIG", original))

    def _databases(self, names):
        patcher = mock.patch.object(
            database_module, "get_filtered_databases",
            mock.AsyncMock(side_effect=lambda hostname=None: databases_for_host(names, hostname)))
        patcher.start()
        self.addCleanup(patcher.stop)

    # --- the setting ---------------------------------------------------------------------------
    def test_written_as_a_mapping_or_as_an_environment_string(self):
        self._with_config(HOST_DATABASES={"Shop-B.Example.": "shop_b"})
        self.assertEqual({"shop-b.example": "shop_b"}, host_databases())
        # An environment variable is a string; both shapes it can take are read.
        self._with_config(HOST_DATABASES="shop-b.example=shop_b, www.shop-b.example=shop_b")
        self.assertEqual("shop_b", host_database("www.shop-b.example"))
        self._with_config(HOST_DATABASES='{"shop-b.example": "shop_b"}')
        self.assertEqual("shop_b", host_database("shop-b.example"))

    def test_the_host_is_matched_without_its_port_case_or_trailing_dot(self):
        self._with_config(HOST_DATABASES={"shop-b.example": "shop_b"})
        self.assertEqual("shop_b", host_database("SHOP-B.example:443"))
        self.assertIsNone(host_database("shop-a.example"))
        self.assertIsNone(host_database(None))

    def test_unset_ties_nothing(self):
        self._with_config(HOST_DATABASES=None)
        self.assertEqual({}, host_databases())
        self.assertIsNone(host_database("shop-b.example"))

    # --- which database a request is served --------------------------------------------------
    async def test_a_visitor_with_no_cookie_is_served_the_hosts_database(self):
        # Ahead of DEFAULT_DB, which would otherwise answer every host on the server alike.
        self._with_config(HOST_DATABASES={"shop-b.example": "shop_b"}, DEFAULT_DB="shop_a")
        self._databases(["shop_a", "shop_b"])
        self.assertEqual("shop_b", await resolve_deployment_db(hostname="shop-b.example"))
        self.assertEqual("shop_a", await resolve_deployment_db(hostname="server.example"))

    async def test_several_databases_and_no_default_still_resolve_on_a_tied_host(self):
        self._with_config(HOST_DATABASES={"shop-b.example": "shop_b"}, DEFAULT_DB=None)
        self._databases(["shop_a", "shop_b"])
        self.assertEqual("shop_b", await resolve_deployment_db(hostname="shop-b.example"))
        # An untied host is the question it always was: several, no default — ask.
        self.assertIsNone(await resolve_deployment_db(hostname="server.example"))

    async def test_the_middleware_serves_the_tied_database_to_a_request_naming_none(self):
        self._with_config(HOST_DATABASES={"shop-b.example": "shop_b"}, DEFAULT_DB=None)
        self._databases(["shop_a", "shop_b"])
        request = SimpleNamespace(url=SimpleNamespace(path="/shop"),
                                  headers={"host": "shop-b.example"}, cookies={})
        middleware = RequestMiddleware.__new__(RequestMiddleware)
        self.assertEqual("shop_b", await middleware.process_db(request))

    def test_a_tied_host_serves_no_other_database_whatever_db_filter_says(self):
        self._with_config(HOST_DATABASES={"shop-b.example": "shop_b"}, DB_FILTER=None)
        self.assertTrue(_host_serves(_request("shop-b.example"), "shop_b"))
        self.assertFalse(_host_serves(_request("shop-b.example"), "shop_a"))
        # Every other host is exactly as before: no filter, any database.
        self.assertTrue(_host_serves(_request("server.example"), "shop_a"))

    def test_the_selectors_list_on_a_tied_host_is_its_one_database(self):
        self._with_config(HOST_DATABASES={"shop-b.example": "shop_b"}, DB_FILTER=None)
        self.assertEqual(["shop_b"], databases_for_host(["shop_a", "shop_b"], "shop-b.example"))
        self.assertEqual(["shop_a", "shop_b"],
                         databases_for_host(["shop_a", "shop_b"], "server.example"))

    # --- someone signed in to another database --------------------------------------------------
    async def test_a_cookie_for_another_database_never_shows_its_site_on_a_tied_host(self):
        # A staff user signed in to shop_a on this host (before it was tied to shop_b, or through
        # the server's own name before the domain moved) arrives with shop_a's cookie and token.
        self._with_config(HOST_DATABASES={"shop-b.example": "shop_b"}, DEFAULT_DB=None,
                          STALE_DB_REDIRECT_URL="/session-ended")
        self._databases(["shop_a", "shop_b"])
        request = _request("shop-b.example", "db=shop_a; access_token=tok; refresh_token=ref")
        middleware = RequestMiddleware.__new__(RequestMiddleware)
        response = await middleware.process_db(request)

        # Not served shop_a, and not sent to a "your session ended" page either — shop_a is
        # alive. Sent to `/`, which this host answers with shop_b.
        self.assertEqual(303, response.status_code)
        self.assertEqual("/", response.headers["location"])
        # The cookies naming shop_a are dropped for THIS host only (a cookie is per host), so
        # the user stays signed in to shop_a wherever it is served, and arrives at shop_b anew.
        cleared = response.headers.getlist("set-cookie")
        for name in ("db", "access_token", "refresh_token"):
            self.assertTrue(any(c.startswith(f"{name}=") for c in cleared), name)

        # A background request from a tab of shop_a learns the same answer in JSON.
        xhr = await _stale_db_response(
            _request("shop-b.example", "db=shop_a", accept="application/json"), "shop_a")
        self.assertEqual(409, xhr.status_code)
        self.assertIn(b'"redirect":"/"', xhr.body)

    async def test_a_session_minted_for_another_database_authenticates_nobody_here(self):
        # The same user id names different people in different databases; shop_a's token must
        # never sign anyone in to shop_b.
        token = "host-databases-test-token"
        store_auth_session(token, 1, "shop_a", 60)
        self.addCleanup(lambda: get_valkey("auth_valkey").delete(token))
        self.assertEqual(1, int(resolve_auth_session(token, "shop_a")))
        self.assertIsNone(resolve_auth_session(token, "shop_b"))

    async def test_a_missing_tied_database_does_not_bounce_back_to_itself(self):
        # `/` on a host tied to a database that is not there would land straight back here.
        self._with_config(HOST_DATABASES={"shop-b.example": "shop_b"}, DEFAULT_DB=None,
                          STALE_DB_REDIRECT_URL=None)
        response = await _stale_db_response(_request("shop-b.example"), "shop_b")
        self.assertNotEqual("/", response.headers["location"])
