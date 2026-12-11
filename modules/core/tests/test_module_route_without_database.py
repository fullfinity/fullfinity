# SPDX-License-Identifier: Apache-2.0
"""A module route reached with no database is answered, never run.

On a server hosting several databases, a request that named none (no `db` cookie, a host that
resolves none) used to fall through to the composition of every module on disk and run with no
environment. Public pages survived only because each asked `_handle_database_selection` first;
a route that did not ask — the help center's vote button, a webhook — failed on its first model
read with a 500. The route wrapper now answers such a request itself: a page visit gets
`public_db_bounce` (the answer every public page gives), anything else the 400 an `/api` request
naming no database gets.

Run: ./fullfinity-server -c config.yaml test --module core -k module_route_without_database
"""
import httpx
from fastapi import FastAPI, Request

import fullfinity.engine.api.database as database_api
import fullfinity.engine.config as config_module
from fullfinity.engine.context import env_ctx
from fullfinity.engine.controller import Controller, _register_route, route
from fullfinity.engine.testing import TestCase

_PATH = "/__probe/no-database"
_ran = []


class _Probe(Controller):
    @route(_PATH, methods=["GET", "POST"], auth="none")
    async def probe(self, request: Request):
        _ran.append(request.method)
        return {"ran": True}


def _app():
    app = FastAPI()
    info = _Probe.probe._route_info
    for method in ("get", "post"):
        _register_route(app.router, method, info.path, _Probe, {"info": info, "method": _Probe.probe},
                        [], None, info.kwargs, None)
    return app


_PAGE = {"accept": "text/html,application/xhtml+xml"}


class TestModuleRouteWithoutDatabase(TestCase):
    async def setUp(self):
        await super().setUp()
        _ran.clear()
        self.databases = ["shop", "books"]
        self._real_filtered = database_api.get_filtered_databases
        self._config = config_module.GLOBAL_CONFIG

        async def filtered(hostname=None):
            return list(self.databases)

        database_api.get_filtered_databases = filtered
        config_module.GLOBAL_CONFIG = {**(self._config or {}), "DEFAULT_DB": None, "SHOW_DBS": True}

    async def tearDown(self):
        database_api.get_filtered_databases = self._real_filtered
        config_module.GLOBAL_CONFIG = self._config
        await super().tearDown()

    async def _call(self, method, url, headers=None, bound=False):
        """Call the probe; unless `bound`, with no database environment, as the middleware leaves
        a request that resolved none."""
        token = None if bound else env_ctx.set(None)
        try:
            transport = httpx.ASGITransport(app=_app())
            async with httpx.AsyncClient(transport=transport, base_url="http://multi") as client:
                return await client.request(method, url, headers=headers or {}, follow_redirects=False)
        finally:
            if token is not None:
                env_ctx.reset(token)

    async def test_a_fetch_gets_the_not_tied_to_a_database_answer(self):
        response = await self._call("POST", _PATH, headers={"accept": "*/*"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "REQUEST_NOT_TIED_TO_DB")
        self.assertEqual(_ran, [])

    async def test_a_page_visit_is_sent_to_the_database_selector(self):
        response = await self._call("GET", _PATH, headers=_PAGE)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/web/database-selector")
        self.assertEqual(_ran, [])

    async def test_a_db_link_plants_its_cookie_and_keeps_the_address(self):
        response = await self._call("GET", f"{_PATH}?db=books&token=abc", headers=_PAGE)
        self.assertEqual(response.status_code, 303)
        self.assertIn("db=books", response.headers["set-cookie"])
        self.assertEqual(response.headers["location"], f"{_PATH}?token=abc")
        self.assertEqual(_ran, [])

    async def test_no_database_yet_goes_to_the_control_panel(self):
        self.databases = []
        response = await self._call("GET", _PATH, headers=_PAGE)
        self.assertEqual(response.headers["location"], "/web/control-panel")
        self.assertEqual(_ran, [])

    async def test_a_request_bound_to_a_database_runs_the_route(self):
        response = await self._call("POST", _PATH, bound=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(_ran, ["POST"])
