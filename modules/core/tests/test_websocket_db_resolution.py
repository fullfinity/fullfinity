# SPDX-License-Identifier: Apache-2.0
"""The socket must ask the same "which database?" question the requests beside it ask.

Sessions are database-bound, so a socket that resolves no database authenticates nobody. The
WebSocket handshake used to read the `db` cookie and nothing else, while every HTTP request went
through the middleware's full chain — so a browser that was never made to choose a database (one
database on the server, or DEFAULT_DB naming it) carried no such cookie, its requests all
resolved, and its socket was refused forever: the app worked and permanently showed "offline".
"""
from unittest import mock

from fullfinity.engine import config as config_module
from fullfinity.engine.api import database as database_module
from fullfinity.engine.api.auth import store_auth_session
from fullfinity.engine.api.database import resolve_deployment_db
from fullfinity.engine.testing import TestCase
from fullfinity.engine.valkey import get_valkey


class _Accepted(Exception):
    """Raised by the fake socket's accept() — the handshake got past every gate."""


class _FakeWebSocket:
    """Enough of a WebSocket to drive the handshake and record how it ended."""

    def __init__(self, host="localhost:8000"):
        self.headers = {"host": host}
        self.closed_with = None

    async def accept(self):
        raise _Accepted()

    async def close(self, code=1000, reason=""):
        self.closed_with = (code, reason)


class TestResolveDeploymentDb(TestCase):
    def _with_config(self, **values):
        original = config_module.GLOBAL_CONFIG
        config_module.GLOBAL_CONFIG = dict(original or {})
        config_module.GLOBAL_CONFIG.update(values)
        self.addCleanup(lambda: setattr(config_module, "GLOBAL_CONFIG", original))

    def _databases(self, names):
        patcher = mock.patch.object(
            database_module, "get_filtered_databases", mock.AsyncMock(return_value=names)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_a_caller_that_names_a_database_is_taken_at_its_word(self):
        self._with_config(DEFAULT_DB="configured")
        self._databases(["configured", "other"])
        self.assertEqual("other", await resolve_deployment_db("other"))

    async def test_the_deployments_own_answer_comes_next(self):
        self._with_config(DEFAULT_DB="configured")
        self._databases(["configured", "other"])
        self.assertEqual("configured", await resolve_deployment_db(None))

    async def test_one_database_needs_no_configuration_and_no_cookie(self):
        self._with_config(DEFAULT_DB=None)
        self._databases(["only_one"])
        self.assertEqual("only_one", await resolve_deployment_db(None))

    async def test_several_databases_and_no_default_is_an_unanswered_question(self):
        # Not a guess: the caller is meant to ask (a selector, a 400), not be sent somewhere.
        self._with_config(DEFAULT_DB=None)
        self._databases(["one", "two"])
        self.assertIsNone(await resolve_deployment_db(None))

    async def test_an_unreachable_database_layer_answers_nothing(self):
        self._with_config(DEFAULT_DB=None)
        patcher = mock.patch.object(
            database_module, "get_filtered_databases", mock.AsyncMock(side_effect=OSError("down"))
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertIsNone(await resolve_deployment_db(None))


class TestWebSocketDatabaseResolution(TestCase):
    def _with_config(self, **values):
        original = config_module.GLOBAL_CONFIG
        config_module.GLOBAL_CONFIG = dict(original or {})
        config_module.GLOBAL_CONFIG.update(values)
        self.addCleanup(lambda: setattr(config_module, "GLOBAL_CONFIG", original))

    def _session_for(self, db):
        token = f"test_ws_session_{db}"
        store_auth_session(token, 1, db, 60)
        self.addCleanup(lambda: get_valkey("auth_valkey").delete(token))
        return token

    def _databases(self, names):
        patcher = mock.patch.object(
            database_module, "get_filtered_databases", mock.AsyncMock(return_value=names)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _handshake(self, token, db_cookie):
        from fullfinity.engine.api.api import websocket_endpoint

        socket = _FakeWebSocket()
        try:
            await websocket_endpoint(socket, access_token=token, db=db_cookie)
        except _Accepted:
            return "accepted", socket
        return "closed", socket

    async def test_a_cookieless_tab_connects_when_the_server_serves_one_database(self):
        self._with_config(DEFAULT_DB=None)
        self._databases(["only_one"])
        outcome, socket = await self._handshake(self._session_for("only_one"), None)
        self.assertEqual("accepted", outcome, f"handshake refused: {socket.closed_with}")

    async def test_a_cookieless_tab_connects_against_the_configured_default(self):
        self._with_config(DEFAULT_DB="configured")
        self._databases(["configured", "other"])
        outcome, socket = await self._handshake(self._session_for("configured"), None)
        self.assertEqual("accepted", outcome, f"handshake refused: {socket.closed_with}")

    async def test_a_session_from_another_database_still_authenticates_nobody(self):
        # The fallback resolves the question, it does not widen what a session is good for.
        self._with_config(DEFAULT_DB=None)
        self._databases(["only_one"])
        outcome, socket = await self._handshake(self._session_for("elsewhere"), None)
        self.assertEqual("closed", outcome)
        self.assertEqual(1008, socket.closed_with[0])

    async def test_a_dead_database_is_reported_on_an_ACCEPTED_socket(self):
        # A close sent before the accept is not a close — the server answers the upgrade with an
        # HTTP 403 and the code is discarded, so the client's "this database is gone, re-select"
        # handling never ran and the tab reconnected forever instead.
        self._with_config(DEFAULT_DB=None)
        self._databases(["still_here"])
        token = self._session_for("dropped")
        socket = _FakeWebSocket()
        accepted = []

        async def _accept():
            accepted.append(True)

        socket.accept = _accept
        from fullfinity.engine.api.api import websocket_endpoint

        await websocket_endpoint(socket, access_token=token, db="dropped")
        self.assertTrue(accepted, "the socket must be accepted before a 4404 close")
        self.assertEqual(4404, socket.closed_with[0])


class TestHttpResolutionUsesTheHost(TestCase):
    """An HTTP request that names no database resolves against the host it reached — as the
    WebSocket already did. The middleware asked with no host, so a host-keyed DB_FILTER
    (`%s` per subdomain) matched nothing and a header-less caller (an MCP connector, which
    cannot add one to an OAuth connection) was refused."""

    async def test_the_middleware_hands_the_resolver_the_request_host(self):
        from types import SimpleNamespace

        from fullfinity.engine.middleware import RequestMiddleware, request_host

        asked = {}

        async def resolver(named=None, hostname=None):
            asked["hostname"] = hostname
            return None  # unanswered — the middleware then refuses, which ends the call here

        patcher = mock.patch.object(database_module, "resolve_deployment_db", resolver)
        patcher.start()
        self.addCleanup(patcher.stop)

        request = SimpleNamespace(
            method="POST",   # an MCP call: answered as JSON, never the browser's error page
            url=SimpleNamespace(path="/mcp"),
            headers={"host": "acme.example.com:8443"},
            cookies={},
        )
        middleware = RequestMiddleware.__new__(RequestMiddleware)
        response = await middleware.process_db(request)

        self.assertEqual(asked.get("hostname"), "acme.example.com")
        self.assertEqual(request_host(request), "acme.example.com", "the port is not the host")
        self.assertEqual(response.status_code, 400)
