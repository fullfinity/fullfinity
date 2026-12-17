# SPDX-License-Identifier: Apache-2.0
"""On a Cloud pool node a request may serve the one database its address names, and no other is
ever listed (fullfinity-core#412).

A pool node ties each workspace's address to its database in Caddy, which overwrites X-DB-NAME on
every request (the app's port is reachable only through Caddy). The app ignored that when it
listed databases: the unauthenticated selector endpoint and the page-load resolution filtered by
the host's own tie, which pool nodes do not set — so a node with two workspaces named both to
anyone, and sent each address's visitors (a new owner's set-password link among them) to a picker.

Run: ./fullfinity-server -c config.yaml test --module core -k pool_node_serves
"""
from starlette.requests import Request

import fullfinity.engine.api.database as database_api
import fullfinity.engine.config as config_module
import fullfinity.engine.db as db_module
from fullfinity.engine.middleware import request_ctx, set_request_ctx
from fullfinity.engine.testing import TestCase
from fullfinity.engine.web_page import public_db_bounce

TENANTS = ["saas_acme_00004_4", "saas_beta_00005_5"]


def _request(path="/reset-password", query="token=t"):
    return Request({"type": "http", "method": "GET", "path": path,
                    "query_string": query.encode(), "headers": []})


class TestPoolNodeServesItsOwnDatabase(TestCase):
    async def setUp(self):
        await super().setUp()
        self._config = config_module.GLOBAL_CONFIG
        self._cached = db_module.cached_database_names

        self.reads = []
        self._changed = db_module.database_list_changed

        async def names():
            self.reads.append(self.announced)
            return list(TENANTS) + (["saas_new_00006_6"] if self.announced else [])

        def changed():
            self.announced = True

        self.announced = False
        db_module.database_list_changed = changed

        db_module.cached_database_names = names
        config_module.GLOBAL_CONFIG = {**(self._config or {}), "FULLFINITY_SAAS": True,
                                       "SHOW_DBS": True, "DEFAULT_DB": None}
        self._ctx = request_ctx.set({})

    async def tearDown(self):
        request_ctx.reset(self._ctx)
        db_module.cached_database_names = self._cached
        db_module.database_list_changed = self._changed
        config_module.GLOBAL_CONFIG = self._config
        await super().tearDown()

    async def test_a_request_lists_only_the_database_its_address_names(self):
        set_request_ctx("pool_db", "saas_beta_00005_5")   # Caddy's header, as the middleware records it
        self.assertEqual(await database_api.get_filtered_databases(), ["saas_beta_00005_5"])

    async def test_the_unauthenticated_list_names_no_other_workspace(self):
        set_request_ctx("pool_db", "saas_acme_00004_4")
        listed = await database_api.list_databases(_request("/get_databases", ""))
        self.assertEqual(listed, ["saas_acme_00004_4"])

    async def test_a_page_with_no_cookie_is_its_own_workspace_not_a_picker(self):
        """The new owner's set-password link opened a 'Select a database' page instead."""
        set_request_ctx("pool_db", "saas_beta_00005_5")
        response, available = await public_db_bounce(_request(), "reset-password")
        self.assertEqual(available, ["saas_beta_00005_5"])
        self.assertTrue(response is None or "database-selector" not in
                        (response.headers.get("location") or ""), response)

    async def test_a_workspace_newer_than_the_cached_list_is_served(self):
        """Set up within the list's cache lifetime: its address showed the picker for up to a
        minute, to the owner clicking their invitation (journey run 49568730108)."""
        set_request_ctx("pool_db", "saas_new_00006_6")
        self.assertEqual(await database_api.get_filtered_databases(), ["saas_new_00006_6"])
        self.assertEqual(self.reads, [False, True],
                         "announced as changed (dropping any mid-build verdict) and read again")

    async def test_a_listed_workspace_reads_nothing_afresh(self):
        set_request_ctx("pool_db", "saas_beta_00005_5")
        await database_api.get_filtered_databases()
        self.assertEqual(self.reads, [False])

    async def test_an_address_with_no_database_lists_nothing(self):
        set_request_ctx("pool_db", "")
        self.assertEqual(await database_api.get_filtered_databases(), [])

    async def test_outside_a_request_the_list_is_unchanged(self):
        """Jobs and the CLI on a pool node still see every database they run for."""
        self.assertEqual(sorted(await database_api.get_filtered_databases()), sorted(TENANTS))


class TestPoolNodeThroughTheApp(TestPoolNodeServesItsOwnDatabase):
    """The same, as a browser reaches it: through every middleware the server runs, with the
    header Caddy stamps. The tests above set the recorded database by hand, so a middleware that
    never recorded it passed them all while the node still listed every workspace (run 26)."""

    async def _get(self, path, db=None):
        import httpx
        from fastapi import FastAPI

        from fullfinity.engine.middleware import RequestMiddleware

        app = FastAPI()
        app.include_router(database_api.router)
        app.add_middleware(RequestMiddleware)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="https://ws.example.test") as c:
            headers = {"X-Forwarded-Proto": "https"}
            if db is not None:
                headers["X-DB-NAME"] = db
            return await c.get(path, headers=headers, follow_redirects=False)

    async def test_the_selector_endpoint_names_only_the_address_database(self):
        response = await self._get("/get_databases", "saas_beta_00005_5")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), ["saas_beta_00005_5"])

    async def test_the_node_agent_asking_from_inside_is_not_refused_every_database(self):
        """The agent asks the app's health with no X-DB-NAME (it is inside the node, not behind
        Caddy). Read as "no database", a node holding ONE workspace was down for good after an
        upgrade: the agent asks again by name only when there are several (fullfinity-core#414)."""
        db_module.cached_database_names = self._one

        response = await self._get("/get_databases")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), ["saas_acme_00004_4"])

    async def _one(self):
        return ["saas_acme_00004_4"]
