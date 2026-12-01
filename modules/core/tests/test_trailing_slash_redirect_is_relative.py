# SPDX-License-Identifier: Apache-2.0
"""The trailing-slash redirect is RELATIVE, so a proxied site keeps its visitor's scheme and host.

Built absolute from what the app process saw, it sent `https://site/pricing/` to
`http://site/pricing` behind every TLS-terminating proxy — silently, since the redirect still
"worked" through the proxy's own HTTP→HTTPS hop. Found moving fullfinity.com behind Caddy, where
94 of 95 indexed URLs redirected to plain HTTP.
"""

from starlette.requests import Request

from fullfinity.engine.middleware import TrailingSlashMiddleware
from fullfinity.engine.testing import TestCase


def _request(path, query=""):
    return Request({"type": "http", "method": "GET", "scheme": "http", "path": path,
                    "query_string": query.encode(), "server": ("app", 8000),
                    "headers": [(b"host", b"app:8000")]})


async def _never(request):
    raise AssertionError("a trailing-slash URL must redirect, not be served")


class TestTrailingSlashRedirectIsRelative(TestCase):
    async def test_redirect_target_is_path_only(self):
        response = await TrailingSlashMiddleware(app=None).dispatch(_request("/pricing/"), _never)
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers["location"], "/pricing")

    async def test_query_string_survives(self):
        response = await TrailingSlashMiddleware(app=None).dispatch(
            _request("/blog/page/2/", "utm_source=x&ref=y"), _never)
        self.assertEqual(response.headers["location"], "/blog/page/2?utm_source=x&ref=y")
