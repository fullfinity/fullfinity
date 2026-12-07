# SPDX-License-Identifier: Apache-2.0
"""The trailing-slash redirect is RELATIVE, so a proxied site keeps its visitor's scheme and host.

Built absolute from what the app process saw, it sent `https://site/pricing/` to
`http://site/pricing` behind every TLS-terminating proxy — silently, since the redirect still
"worked" through the proxy's own HTTP→HTTPS hop. Found moving fullfinity.com behind Caddy, where
94 of 95 indexed URLs redirected to plain HTTP.
"""

import httpx

from fullfinity.engine.middleware import TrailingSlashMiddleware
from fullfinity.engine.testing import TestCase


async def _never(scope, receive, send):
    raise AssertionError("a trailing-slash URL must redirect, not be served")


async def _get(path):
    transport = httpx.ASGITransport(app=TrailingSlashMiddleware(_never))
    async with httpx.AsyncClient(transport=transport, base_url="http://app:8000") as client:
        return await client.get(path, follow_redirects=False)


class TestTrailingSlashRedirectIsRelative(TestCase):
    async def test_redirect_target_is_path_only(self):
        response = await _get("/pricing/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers["location"], "/pricing")

    async def test_query_string_survives(self):
        response = await _get("/blog/page/2/?utm_source=x&ref=y")
        self.assertEqual(response.headers["location"], "/blog/page/2?utm_source=x&ref=y")
