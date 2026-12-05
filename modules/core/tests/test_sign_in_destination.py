# SPDX-License-Identifier: Apache-2.0
"""Where a user lands after signing in is the server's answer, and a customer never lands in
the app.

Sign-in used to send everyone to ``/app`` and leave it to the ``/app`` gate to forward a
customer (portal) account to the portal. But the app's offline cache served ``/app`` without
asking the server, so on a browser that had loaded the app before, a customer got the app's
shell: every call was refused, the shell sent them to sign in, and signing in led back to the
shell. Nothing raised; the customer simply could not reach the portal from that browser.

Now ``/auth/authenticate`` (and the second-factor step, and single sign-on) answer
``redirect`` from one function, and a shell that loads for an account refused by the app is
told the customer home instead of being sent back to sign in.
"""
import re
import json
from unittest import mock

from starlette.requests import Request

from fullfinity.engine import controller, totp
from fullfinity.engine.api import auth
from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.passwords import hash_password
from fullfinity.engine.testing import TestCase


def _request(path="/auth/authenticate", accept=b"application/json"):
    return Request({"type": "http", "method": "POST", "path": path, "query_string": b"",
                    "headers": [(b"accept", accept)], "client": ("203.0.113.7", 1234)})


class TestSignInDestination(TestCase):
    async def setUp(self):
        await super().setUp()
        for patcher in (mock.patch.object(auth, "_require_altcha", lambda payload: None),
                        mock.patch.object(controller, "_noninternal_home", "/portal")):
            patcher.start()
            self.addCleanup(patcher.stop)
        await self.env.valstore("auth").clear()
        self.addCleanup(self.env.valstore("auth").clear)
        Group = get_model("Group")
        with elevate():
            portal = await Group.filter(identifier="core_portal").get()
            internal = await Group.filter(identifier="core_internal").get()
            self.customer = (await get_model("User").create(
                name="Customer", email="customer.signin@example.com",
                hashed_password=hash_password("right-password"),
                groups=[["set", [portal.id]]]))[0]
            self.staff = (await get_model("User").create(
                name="Staff", email="staff.signin@example.com",
                hashed_password=hash_password("right-password"),
                groups=[["set", [internal.id]]]))[0]
        # The groups the gates read are the user registry's, as for a real request.
        self.assertNotIn("core_internal", self.env.user_registry[self.customer.id]["group_names"])
        self.assertIn("core_internal", self.env.user_registry[self.staff.id]["group_names"])

    async def _sign_in(self, user, next_url=None):
        response = await auth.authenticate(
            auth.UserAuth(email=user.email, password="right-password", next=next_url), _request())
        self.assertEqual(response.status_code, 200)
        return json.loads(response.body)["redirect"]

    async def test_a_customer_lands_on_the_customer_home(self):
        self.assertEqual(await self._sign_in(self.customer), "/portal")

    async def test_a_customer_is_never_sent_into_the_app(self):
        # The shell bounces to /login?next=/app — honouring that is the loop.
        for next_url in ("/app", "/app/sales?id=3", "/app#x"):
            self.assertEqual(await self._sign_in(self.customer, next_url), "/portal")

    async def test_a_customer_goes_to_the_page_they_asked_for(self):
        self.assertEqual(await self._sign_in(self.customer, "/portal/invoices/7"), "/portal/invoices/7")
        self.assertEqual(await self._sign_in(self.customer, "/shop/checkout"), "/shop/checkout")
        self.assertEqual(await self._sign_in(self.customer, "/apps/store"), "/apps/store")
        # A link inside the query is part of the page, not a different site.
        self.assertEqual(await self._sign_in(self.customer, "/shop?back=https://example.com"),
                         "/shop?back=https://example.com")

    async def test_staff_land_in_the_app(self):
        self.assertEqual(await self._sign_in(self.staff), "/app")

    async def test_staff_go_to_the_page_they_asked_for(self):
        self.assertEqual(await self._sign_in(self.staff, "/app/sales?id=3"), "/app/sales?id=3")
        self.assertEqual(await self._sign_in(self.staff, "/portal/invoices/7"), "/portal/invoices/7")

    async def test_a_next_off_this_site_is_ignored(self):
        for next_url in ("//evil.com", "https://evil.com/app", "/\\evil.com", "/\t/evil.com", "/\n/evil.com",
                         "/login", "/login?next=/app"):
            self.assertEqual(await self._sign_in(self.staff, next_url), "/app")
            self.assertEqual(await self._sign_in(self.customer, next_url), "/portal")

    async def test_the_second_factor_answers_the_same(self):
        secret = totp.generate_secret()
        with elevate():
            await self.customer.update(totp_secret=secret, totp_enabled=True)
        pending = auth.create_2fa_pending_token(self.customer.id, self.env.db_name)
        response = await auth.twofa_verify(
            _request("/auth/2fa/verify"),
            auth.TwoFAVerify(code=totp.totp_now(secret), pending_token=pending, next="/app"))
        self.assertEqual(json.loads(response.body)["redirect"], "/portal")


class TestRefusedShellGoesHome(TestCase):
    """The app's shell, loaded for an account the app refuses, is told where that account
    belongs — not sent to sign in, which only brought it back. The exception handler answers
    a page with a redirect to it and an API call with it as `home`."""

    def test_a_customer_refused_by_the_app_goes_to_the_customer_home(self):
        with mock.patch.object(controller, "_noninternal_home", "/portal"):
            self.assertEqual(controller.refused_account_home("ACCESS_DENIED_INTERNAL_ONLY"), "/portal")
            # Signed out, or a guest: signing in is the answer.
            self.assertIsNone(controller.refused_account_home("ACCESS_DENIED_USER_REQUIRED"))
            self.assertIsNone(controller.refused_account_home("TOKEN_INVALID_OR_EXPIRED"))

    def test_the_exception_handler_asks_it(self):
        from pathlib import Path

        source = (Path(__file__).resolve().parents[3] / "main.py").read_text()
        start = source.index("async def http_exception_handler")
        # The handler runs to the next top-level definition, whatever follows it in the file.
        following = re.search(r"\n(?:@|def |async def |class )", source[start + 1:])
        handler = source[start:start + 1 + following.start()] if following else source[start:]
        self.assertEqual(handler.count("refused_account_home(exc.detail)"), 2,
                         "both the page redirect and the API answer must name the customer home")


class TestAppNavigationsAskTheServer(TestCase):
    """The built service worker never answers a page navigation from its cache before asking
    the server. It used to serve the cached shell for every /app navigation, which skipped the
    server's gate (a customer forwarded to the portal); and with the fallback merely left
    unset, the build plugin serves the shell for EVERY navigation, the sign-in page included.
    Both are silent: the page simply comes up as the app."""

    def test_the_built_worker_serves_no_navigation_from_the_cache_first(self):
        import re
        from pathlib import Path

        sw = (Path(__file__).resolve().parents[4] / "static" / "sw.js").read_text()
        self.assertIsNone(re.search(r"\)\.createHandlerBoundToURL\(", sw),
                          "a cache-first navigation route is back — see navigateFallback in app/vite.config.mjs")
        self.assertIn("app-navigations", sw, "the network-first /app navigation route is missing")
