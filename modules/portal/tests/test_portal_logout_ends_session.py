# SPDX-License-Identifier: Apache-2.0
"""The portal's sign-out link ends the session on the server, not only in the browser.

It used to delete the cookies and nothing else: a copied access token kept working for its
remaining hours and the refresh token for fourteen days.

Run with:
    ./fullfinity-server -c config.yaml test --module portal -k PortalLogout
"""
from fastapi import HTTPException
from starlette.requests import Request

from fullfinity.engine.api import auth
from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.passwords import hash_password
from fullfinity.engine.testing import TestCase
from fullfinity.modules.portal.routes.portal import PortalController


class TestPortalLogoutEndsSession(TestCase):
    async def test_portal_sign_out_ends_the_session(self):
        with elevate():
            user = (await get_model("User").create(
                name="Portal Leaver", email="portal.leaver@example.com",
                hashed_password=hash_password("first-password")))[0]
        tokens = auth.mint_session(user.id)
        cookie = f"access_token={tokens['access_token']}; refresh_token={tokens['refresh_token']}"
        request = Request({"type": "http", "method": "GET", "path": "/portal/logout",
                           "query_string": b"", "headers": [(b"cookie", cookie.encode())]})

        await PortalController().portal_logout(request)

        self.assertIsNone(auth.resolve_auth_session(tokens["access_token"], self.env.db_name),
                          "the access token still worked after the portal sign-out")
        with self.assertRaises(HTTPException):
            await auth.validate_refresh_token(tokens["refresh_token"])
