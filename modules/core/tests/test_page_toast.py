# SPDX-License-Identifier: Apache-2.0
"""A message a form's redirect queues is shown once, on the next page, as the site's toast —
and only the server can write it.

It replaced `?saved=1` / `?comment=pending` / `?err=<text>` in the address: a page printing
text from its own address can be made to say (or, unescaped, run) anything — the account
portal did exactly that with `?err=`.

Run: ./fullfinity-server -c config.yaml test --module core -k test_page_toast
"""

from http.cookies import SimpleCookie

from fullfinity.engine.page_toast import COOKIE, read_toast, redirect_with_toast, take_toast
from fullfinity.engine.testing import TestCase


class _Req:
    def __init__(self, cookies=None):
        self.cookies = dict(cookies or {})
        self.query_params = {}
        self.headers = {}


def _cookies(response):
    jar = SimpleCookie()
    for header in response.headers.getlist("set-cookie"):
        jar.load(header)
    return {k: m.value for k, m in jar.items()}


class TestPageToast(TestCase):
    async def test_redirect_carries_a_signed_message_and_a_clean_address(self):
        response = redirect_with_toast("/blog/post#comments", "Thanks!", "success")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/blog/post#comments")
        header = response.headers["set-cookie"]
        self.assertIn("httponly", header.lower())
        self.assertEqual(read_toast(_Req(_cookies(response))), {"type": "success", "message": "Thanks!"})

    async def test_a_forged_or_altered_cookie_is_ignored(self):
        response = redirect_with_toast("/", "Real message")
        value = _cookies(response)[COOKIE]
        payload, _, signature = value.rpartition(".")
        self.assertIsNone(read_toast(_Req({COOKIE: payload + "x." + signature})))
        self.assertIsNone(read_toast(_Req({COOKIE: "eyJtIjoiaGkifQ.deadbeef"})))
        self.assertIsNone(read_toast(_Req({COOKIE: "garbage"})))

    async def test_page_mounts_it_escaped_and_reports_it_consumed(self):
        response = redirect_with_toast("/", "<img src=x onerror=alert(1)>", "error")
        html, consumed = take_toast(_Req(_cookies(response)), "<html><body><p>page</p></body></html>")
        self.assertTrue(consumed)
        self.assertIn('data-component="PageToast"', html)
        self.assertNotIn("<img", html)
        self.assertTrue(html.endswith("</body></html>"), "mounted inside the body")

    async def test_no_cookie_no_change(self):
        html, consumed = take_toast(_Req(), "<body></body>")
        self.assertEqual((html, consumed), ("<body></body>", False))

    async def test_the_page_response_clears_it(self):
        from fullfinity.modules.core.routes.web import WebController

        response = redirect_with_toast("/", "Once only")
        request = _Req(_cookies(response))
        request.cookies["access_token"] = "x"  # skip the guest-token issue path
        page = await WebController()._build_response(request, "<body></body>", {"current_db": "x"})
        self.assertIn("PageToast", page.body.decode())
        self.assertIn(f'{COOKIE}=""', page.headers.get("set-cookie", ""))
