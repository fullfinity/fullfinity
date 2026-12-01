# SPDX-License-Identifier: Apache-2.0
"""A public page is SERVED to a visitor with no `db` cookie when the deployment knows its database.

It used to be bounced — 303 to the same address, planting the cookie. A browser follows that
once. A search-engine crawler keeps no cookies, so it received the same redirect on every request
and never saw a page: the public website of every single-database deployment (a customer's shop,
fullfinity.com itself) could not be indexed, and nothing anywhere reported it. Three copies of the
decision (the engine router's `/`, its catch-all, and WebController) had each carried the bounce.

`public_db_bounce` is now the one decision; these tests pin each of its answers.

Run: ./fullfinity-server -c config.yaml test --module core -k needs_no_cookie
"""

from starlette.requests import Request

import fullfinity.engine.api.database as database_api
import fullfinity.engine.config as config_module
from fullfinity.engine.testing import TestCase
from fullfinity.engine.web_page import public_db_bounce


def _request(path="/about", query="", cookie=None):
    headers = [(b"cookie", f"db={cookie}".encode())] if cookie else []
    return Request({"type": "http", "method": "GET", "path": path,
                    "query_string": query.encode(), "headers": headers})


class TestPublicPageNeedsNoCookie(TestCase):
    async def setUp(self):
        await super().setUp()
        self._real_filtered = database_api.get_filtered_databases
        self._config = config_module.GLOBAL_CONFIG
        self.databases = ["shop"]

        async def filtered(hostname=None):
            return list(self.databases)

        database_api.get_filtered_databases = filtered
        config_module.GLOBAL_CONFIG = {**(self._config or {}), "DEFAULT_DB": None, "SHOW_DBS": False}

    async def tearDown(self):
        database_api.get_filtered_databases = self._real_filtered
        config_module.GLOBAL_CONFIG = self._config
        await super().tearDown()

    async def test_one_database_no_cookie_is_served(self):
        # The crawler's visit: no cookie, ever. It must get the page, not a redirect.
        response, available = await public_db_bounce(_request(), "about")
        self.assertIsNone(response)
        self.assertEqual(available, ["shop"])

    async def test_default_db_no_cookie_is_served(self):
        self.databases = ["shop", "staging_copy"]
        config_module.GLOBAL_CONFIG["DEFAULT_DB"] = "shop"
        response, _ = await public_db_bounce(_request(), "about")
        self.assertIsNone(response)

    async def test_valid_cookie_is_served(self):
        response, _ = await public_db_bounce(_request(cookie="shop"), "about")
        self.assertIsNone(response)

    async def test_stale_cookie_is_replaced(self):
        # A cookie naming a database no longer served would be resent forever — replace it.
        response, _ = await public_db_bounce(_request(cookie="gone"), "about")
        self.assertEqual(response.status_code, 303)
        self.assertIn("db=shop", response.headers.get("set-cookie", ""))

    async def test_db_query_plants_cookie_and_keeps_other_params(self):
        response, _ = await public_db_bounce(_request(query="db=shop&token=abc"), "pay")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/pay?token=abc")
        self.assertIn("db=shop", response.headers.get("set-cookie", ""))

    async def test_several_databases_none_chosen_still_asks(self):
        self.databases = ["a", "b"]
        config_module.GLOBAL_CONFIG["SHOW_DBS"] = True
        response, _ = await public_db_bounce(_request(), "about")
        self.assertEqual(response.headers["location"], "/web/database-selector")


class TestRequestDbWithoutCookie(TestCase):
    async def test_request_db_is_the_served_database(self):
        # Inside a request the middleware has bound an env; a request with no cookie still
        # belongs to that database — the controller lookup must say so.
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.web_page import _request_db

        self.assertEqual(_request_db(_request()), env_ctx.get().db_name)
