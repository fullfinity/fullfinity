# SPDX-License-Identifier: Apache-2.0
"""A page whose route refuses its record is a page, not a JSON dump.

A browser following a link to another account's portal record, or to one that no longer
exists, used to be shown the API's error body — `{"error": "Access Denied", ...}` — printed in
the window. A navigation now gets the site's own not-found page (the same one a mistyped URL
gets; under /portal, the portal's own — see portal's test_portal_not_available_page), while the app's API calls and a page script's fetch keep the JSON body they read.

Run: ./fullfinity-server -c config.yaml test --module core -k refused_page_navigation
"""
import json

from starlette.requests import Request

import fullfinity.engine.middleware as middleware
import fullfinity.engine.web_page as web_page
from fullfinity.engine.exceptions import AccessError, LicenseError, MissingError
from fullfinity.engine.testing import TestCase

_THEMED = "<html><body>the site's own not-found page</body></html>"


def _request(path, accept, method="GET"):
    return Request({"type": "http", "method": method, "path": path, "query_string": b"",
                    "headers": [(b"accept", accept.encode())]})


_NAVIGATION = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"


class _Controller:
    async def render_not_found(self, request):
        return _THEMED


class TestRefusedPageNavigation(TestCase):
    async def setUp(self):
        await super().setUp()
        self.mw = middleware.RequestMiddleware(app=lambda *a: None)
        self._real_controller = web_page._get_web_controller
        async def controller(request):
            return _Controller()
        web_page._get_web_controller = controller

    async def tearDown(self):
        web_page._get_web_controller = self._real_controller
        await super().tearDown()

    async def _answer(self, exc, path="/events/registrations/3", accept=_NAVIGATION, method="GET"):
        # No database: the shared renderer is asked directly, without a transaction of its own.
        return await self.mw._refusal_response(_request(path, accept, method), None, exc)

    async def test_a_navigation_refused_access_gets_the_sites_not_found_page(self):
        response = await self._answer(AccessError("You don't have access to this instance."))
        self.assertEqual(response.status_code, 404, "an access refusal must not confirm the record exists")
        self.assertIn("text/html", response.headers["content-type"])
        self.assertEqual(response.body.decode(), _THEMED)

    async def test_a_navigation_to_a_missing_record_gets_the_same_page(self):
        response = await self._answer(MissingError("Record not found"))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.body.decode(), _THEMED)

    async def test_without_a_site_the_standalone_page_answers(self):
        async def bare(request):
            return object()   # no render_not_found
        web_page._get_web_controller = bare
        response = await self._answer(AccessError("nope"))
        self.assertEqual(response.status_code, 404)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertNotIn("Access Denied", response.body.decode())

    async def test_a_fetch_asking_for_json_keeps_the_json(self):
        response = await self._answer(AccessError("You don't have access to this instance."),
                                      accept="application/json")
        self.assertEqual(response.status_code, 403)
        body = json.loads(response.body)
        self.assertEqual(body["details"], "You don't have access to this instance.")

        response = await self._answer(MissingError("Record not found"), accept="*/*")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.body)["details"], "Record not found")

    async def test_api_paths_and_writes_keep_the_json(self):
        response = await self._answer(AccessError("no"), path="/api/execute/X/y")
        self.assertEqual(response.status_code, 403)
        self.assertIn("error", json.loads(response.body))

        response = await self._answer(AccessError("no"), method="POST")
        self.assertEqual(response.status_code, 403)
        self.assertIn("error", json.loads(response.body))

    async def test_a_licence_refusal_is_never_a_page(self):
        response = await self._answer(LicenseError("licensed"))
        self.assertEqual(response.status_code, 403)
        json.loads(response.body)
