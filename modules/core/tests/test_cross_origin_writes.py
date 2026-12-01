# SPDX-License-Identifier: Apache-2.0
"""A write carrying the session cookie must come from the app's own origin.

SameSite=Lax stops another SITE, but every hosted workspace is a subdomain of one site, so a
page on `evil.<domain>` could post to `acme.<domain>` with acme's user's cookie attached.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k CrossOriginWrites
"""
from unittest import mock

from starlette.requests import Request

from fullfinity.engine import middleware
from fullfinity.engine.testing import TestCase

HOST = "acme.example.app"


def _request(method="POST", origin=None, referer=None, cookie=True, host=HOST, extra=()):
    headers = [(b"host", host.encode())]
    if cookie:
        headers.append((b"cookie", b"access_token=abc; db=acme"))
    if origin is not None:
        headers.append((b"origin", origin.encode()))
    if referer is not None:
        headers.append((b"referer", referer.encode()))
    headers.extend(extra)
    return Request({"type": "http", "method": method, "path": "/api/execute/Contact/x",
                    "query_string": b"", "headers": headers})


class TestCrossOriginWrites(TestCase):
    def refused(self, request):
        return middleware.cross_origin_write_refused(request)

    def test_a_sibling_subdomain_cannot_write_with_the_cookie(self):
        self.assertTrue(self.refused(_request(origin="https://evil.example.app")))
        self.assertTrue(self.refused(_request(referer="https://evil.example.app/page")))

    def test_the_app_itself_can(self):
        self.assertFalse(self.refused(_request(origin=f"https://{HOST}")))
        self.assertFalse(self.refused(_request(referer=f"https://{HOST}/app/1/2")))

    def test_an_opaque_origin_carrying_the_cookie_is_refused(self):
        self.assertTrue(self.refused(_request(origin="null")))

    def test_reads_and_cookieless_requests_are_out_of_scope(self):
        self.assertFalse(self.refused(_request(method="GET", origin="https://evil.example.app")))
        # An embed on a customer's site, an API key, a webhook: no session cookie.
        self.assertFalse(self.refused(_request(origin="https://customer.example.com", cookie=False)))
        # A non-browser client names no origin at all.
        self.assertFalse(self.refused(_request()))

    def test_a_proxy_that_rewrites_host_keeps_working(self):
        request = _request(origin=f"https://{HOST}", host="127.0.0.1:8000",
                           extra=[(b"x-forwarded-host", HOST.encode())])
        self.assertFalse(self.refused(request))

    def test_origins_the_deployment_lets_carry_credentials(self):
        config = {"CORS_ALLOW_CREDENTIALS": True, "CORS_ORIGIN_REGEX": r"https://partner\.example\.org"}
        with mock.patch.object(middleware, "get_config", lambda key, default=None: config.get(key, default)):
            self.assertFalse(self.refused(_request(origin="https://partner.example.org")))
            self.assertTrue(self.refused(_request(origin="https://evil.example.app")))

    def test_the_websocket_handshake_uses_the_same_rule(self):
        """The socket is cookie-authenticated too; a sibling page must not open it."""
        foreign = {"host": HOST, "origin": "https://evil.example.app"}
        own = {"host": HOST, "origin": f"https://{HOST}"}
        self.assertTrue(middleware.foreign_origin(foreign))
        self.assertFalse(middleware.foreign_origin(own))
