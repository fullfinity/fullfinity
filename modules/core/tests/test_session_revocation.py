# SPDX-License-Identifier: Apache-2.0
"""Sessions end on the server: at logout, on a password change, and when the user is
deactivated.

Before: logout only cleared the browser's cookies, so the access token stayed valid for its
remaining hours and the signed refresh token for fourteen days. A password change ended
nothing. A deactivated user was still authenticated (the request path loads archived users)
and their refresh token kept minting new sessions.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k SessionRevocation
"""
from fastapi import HTTPException
from fullfinity.engine.passwords import hash_password
from starlette.requests import Request
from starlette.responses import Response

from fullfinity.engine.api import auth
from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase


def _request_with(tokens):
    cookie = f"access_token={tokens['access_token']}; refresh_token={tokens['refresh_token']}"
    return Request({"type": "http", "method": "POST", "path": "/auth/logout",
                    "query_string": b"", "headers": [(b"cookie", cookie.encode())]})


class TestSessionRevocation(TestCase):
    async def setUp(self):
        await super().setUp()
        with elevate():
            self.user = (await get_model("User").create(
                name="Sessions", email="sessions@example.com",
                hashed_password=hash_password("first-password")))[0]

    def _resolves(self, tokens):
        return auth.resolve_auth_session(tokens["access_token"], self.env.db_name) == self.user.id

    async def _refreshes(self, tokens):
        try:
            return (await auth.validate_refresh_token(tokens["refresh_token"])).id == self.user.id
        except HTTPException:
            return False

    async def test_logout_ends_the_session_on_the_server(self):
        tokens = auth.mint_session(self.user.id)
        other = auth.mint_session(self.user.id)  # the same user on another device

        auth.logout(_request_with(tokens), Response())

        self.assertFalse(self._resolves(tokens), "the access token still worked after logout")
        self.assertFalse(await self._refreshes(tokens), "the refresh token still renewed after logout")
        self.assertTrue(self._resolves(other), "logout signed out another device")
        self.assertTrue(await self._refreshes(other))

    async def test_a_password_change_ends_every_session(self):
        tokens = auth.mint_session(self.user.id)
        other = auth.mint_session(self.user.id)

        with elevate():
            await self.user.update(hashed_password=hash_password("second-password"))

        for t in (tokens, other):
            self.assertFalse(self._resolves(t), "an access token outlived the password change")
            self.assertFalse(await self._refreshes(t), "a refresh token outlived the password change")
        fresh = auth.mint_session(self.user.id)
        self.assertTrue(self._resolves(fresh))
        self.assertTrue(await self._refreshes(fresh), "a session started after the change was refused")

    async def test_deactivation_ends_every_session(self):
        tokens = auth.mint_session(self.user.id)

        with elevate():
            await self.user.update(active=False)

        self.assertFalse(self._resolves(tokens))
        self.assertFalse(await self._refreshes(tokens), "a deactivated user's refresh token renewed")
        with elevate():
            archived = await get_model("User").filter(id=self.user.id).include_archived().first()
        self.assertTrue(await auth.session_user_refused(archived))

    async def test_the_guest_user_still_holds_a_session(self):
        """Inactive by design — the one inactive account a session is minted for."""
        tokens = await auth.authenticate_guest()
        guest = await auth.validate_refresh_token(tokens["refresh_token"])
        self.assertFalse(await auth.session_user_refused(guest))


class TestEveryLogoutEndsTheSession(TestCase):
    """Every sign-out link ends the session on the server, not only the app's.

    `/auth/logout` revoked the access token and listed the refresh token as signed out, but the
    sign-out links on server-rendered pages (`/web/logout` on the website, `/portal/logout` in
    the portal) only deleted the browser's cookies — a copied access token stayed valid for its
    remaining hours, and the refresh token for fourteen days.
    """

    async def setUp(self):
        await super().setUp()
        with elevate():
            self.user = (await get_model("User").create(
                name="Page Logout", email="page.logout@example.com",
                hashed_password=hash_password("first-password")))[0]

    def _get(self, path, tokens):
        cookie = f"access_token={tokens['access_token']}; refresh_token={tokens['refresh_token']}"
        return Request({"type": "http", "method": "GET", "path": path,
                        "query_string": b"", "headers": [(b"cookie", cookie.encode())]})

    async def _assert_ended(self, tokens):
        self.assertIsNone(auth.resolve_auth_session(tokens["access_token"], self.env.db_name),
                          "the access token still worked after signing out")
        with self.assertRaises(HTTPException):
            await auth.validate_refresh_token(tokens["refresh_token"])

    async def test_the_website_sign_out_ends_the_session(self):
        from fullfinity.modules.core.routes.main import MainController

        tokens = auth.mint_session(self.user.id)
        await MainController().web_logout(self._get("/web/logout", tokens))
        await self._assert_ended(tokens)

    async def test_no_sign_out_deletes_the_session_cookie_by_hand(self):
        """The gate for this class: a sign-out that only deletes the cookie looks identical to a
        real one in the browser and raises nothing. So the session cookie is cleared in exactly
        one place — `end_session` — and anything else that wants to sign out calls it."""
        import pathlib
        import re

        root = pathlib.Path(auth.__file__).resolve().parents[2]
        pattern = re.compile(r"""delete_cookie\(\s*["']access_token["']""")
        offenders = []
        for path in root.rglob("*.py"):
            if "tests" in path.parts or path == pathlib.Path(auth.__file__).resolve():
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if pattern.search(text):
                offenders.append(str(path.relative_to(root)))
        self.assertEqual(offenders, [], "sign out through engine.api.auth.end_session instead")
