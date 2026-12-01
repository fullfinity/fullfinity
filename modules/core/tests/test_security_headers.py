# SPDX-License-Identifier: Apache-2.0
"""Every response carries the browser-side security headers.

None were sent before — not on the app, not on the website, not on an error page — and an
automated penetration scan reported each one missing. What must hold:

* every response gets them, including one a route built itself (an error, a file);
* a response that sets its own value keeps it (a page with a reason to differ still can);
* HSTS only over HTTPS — directly or through the proxy's X-Forwarded-Proto — never over plain
  http://localhost, where it would pin a developer's browser to an HTTPS that is not there.
"""

import httpx
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from fullfinity.engine.middleware import HSTS, SECURITY_HEADERS, SecurityHeadersMiddleware
from fullfinity.engine.testing import TestCase


def _app():
    async def page(request):
        return PlainTextResponse("ok")

    async def framed(request):
        return PlainTextResponse("ok", headers={"X-Frame-Options": "ALLOWALL"})

    async def missing(request):
        return PlainTextResponse("not here", status_code=404)

    app = Starlette(routes=[Route("/", page), Route("/framed", framed), Route("/missing", missing)])
    app.add_middleware(SecurityHeadersMiddleware)
    return app


class SecurityHeadersTest(TestCase):
    async def _get(self, path, base="http://testserver", headers=None):
        transport = httpx.ASGITransport(app=_app())
        async with httpx.AsyncClient(transport=transport, base_url=base) as client:
            return await client.get(path, headers=headers or {})

    async def test_every_response_carries_them_errors_included(self):
        for path in ("/", "/missing"):
            response = await self._get(path)
            for name, value in SECURITY_HEADERS:
                self.assertEqual(response.headers.get(name), value, f"{name} on {path}")

    async def test_a_routes_own_value_is_kept(self):
        response = await self._get("/framed")
        self.assertEqual(response.headers["X-Frame-Options"], "ALLOWALL")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")

    async def test_hsts_only_over_https(self):
        self.assertNotIn("strict-transport-security", (await self._get("/")).headers)
        behind_proxy = await self._get("/", headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(behind_proxy.headers["Strict-Transport-Security"], HSTS)
        direct = await self._get("/", base="https://testserver")
        self.assertEqual(direct.headers["Strict-Transport-Security"], HSTS)
