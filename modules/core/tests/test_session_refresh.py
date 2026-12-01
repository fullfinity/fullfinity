# SPDX-License-Identifier: Apache-2.0
"""A session must renew itself without ever asking for the password again.

An access token lives six hours and is registered in the session store; a refresh token
lives fourteen days, is held only by the browser, and is SIGNED rather than stored. So the
refresh path is what carries a user across both of the routine ways a session ends: the
access token simply ageing out, and the session store being restarted or wiped (it holds
nothing else durable, which is exactly why it is allowed to be thrown away).

Neither worked. Two independent faults, each fatal on its own:

* `sub` is a JWT subject and therefore a STRING, and it was handed straight to a query
  against an integer id column — the driver refused it, so `/auth/refresh` answered 500 to
  every well-formed refresh token there has ever been.
* The renewed session came back in the JSON body only. A browser authenticates by cookie
  and cannot read a token out of a body to use it, so the dead `access_token` cookie stayed
  in place and the retried request failed the same way the first one had.

The visible symptom of both was the same: every six hours, and after every cache restart,
users were dropped at a password prompt.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k SessionRefresh
"""

import hashlib
from datetime import datetime, timedelta

from starlette.requests import Request
from starlette.responses import Response

from fullfinity.engine import middleware
from fullfinity.engine.api import auth as auth_api
from fullfinity.engine.base import get_model
from fullfinity.engine.config import get_config
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


def _request(cookies: dict | None = None) -> Request:
    """A bare ASGI request carrying only the cookies the endpoint reads."""
    raw = []
    if cookies:
        jar = "; ".join(f"{k}={v}" for k, v in cookies.items())
        raw.append((b"cookie", jar.encode()))
    return Request({"type": "http", "method": "POST", "path": "/auth/refresh",
                    "headers": raw, "query_string": b""})


def _set_cookies(response) -> dict:
    """The cookie names a response actually sets, mapped to their values."""
    out = {}
    for key, value in response.raw_headers:
        if key.lower() != b"set-cookie":
            continue
        pair = value.decode().split(";", 1)[0]
        name, _, val = pair.partition("=")
        out[name.strip()] = val.strip()
    return out


class SessionRefreshTest(TestCase):
    async def setUp(self):
        self.env = env_ctx.get()
        self.db = self.env.db_name
        self.me = (await get_model("User").create(
            name="Refresh Subject", email="refresh.subject@example.com", timezone="UTC"
        ))[0]

    def _refresh_token_for(self, user_id, days=None):
        return auth_api.create_refresh_token(
            data={"sub": str(user_id), "db": self.db},
            expires_delta=timedelta(days=days if days is not None
                                    else get_config("REFRESH_TOKEN_EXPIRE_DAYS")),
        )

    async def test_a_string_subject_resolves_to_the_user(self):
        """`sub` is a string by specification — resolving it must not reach the driver as one."""
        user = await auth_api.validate_refresh_token(self._refresh_token_for(self.me.id))
        self.assertEqual(
            user.id, self.me.id,
            "a well-formed refresh token failed to resolve its user — this is the fault that "
            "answered 500 to every refresh and sent the session to a password prompt",
        )

    async def test_the_renewed_session_is_set_as_cookies(self):
        """The browser holds no token it can read; the cookies are the whole handover."""
        response = await auth_api.refresh_token(
            auth_api.RefreshToken(refresh_token=self._refresh_token_for(self.me.id)),
            _request(),
        )
        cookies = _set_cookies(response)
        self.assertIn("access_token", cookies,
                      "no access_token cookie: the browser would have retried with the dead one")
        self.assertIn("refresh_token", cookies)
        self.assertTrue(
            auth_api.resolve_auth_session(cookies["access_token"], self.db),
            "the cookie handed to the browser does not authenticate",
        )

    async def test_the_token_may_arrive_by_cookie_alone(self):
        """The refresh cookie is HttpOnly, so page JavaScript can never put it in a body."""
        token = self._refresh_token_for(self.me.id)
        response = await auth_api.refresh_token(
            auth_api.RefreshToken(), _request({"refresh_token": token}),
        )
        self.assertIn("access_token", _set_cookies(response))

    async def test_a_session_survives_the_store_being_wiped(self):
        """Restarting or clearing the cache must not sign anybody out.

        Nothing else in the cache is a source of truth, so it is deliberately disposable —
        which is only true while the credential that rebuilds a session is the signed refresh
        token rather than anything stored.
        """
        tokens = auth_api.mint_session(self.me.id)
        refresh = tokens["refresh_token"]

        # What a restart of the session store leaves behind: the registration is gone.
        auth_api.get_valkey("auth_valkey").delete(tokens["access_token"])
        self.assertIsNone(
            auth_api.resolve_auth_session(tokens["access_token"], self.db),
            "precondition: the wiped session must no longer authenticate",
        )

        response = await auth_api.refresh_token(
            auth_api.RefreshToken(), _request({"refresh_token": refresh}),
        )
        renewed = _set_cookies(response)["access_token"]
        self.assertEqual(
            auth_api.resolve_auth_session(renewed, self.db), self.me.id,
            "a wiped session did not rebuild itself from the refresh token",
        )

    async def test_an_expired_refresh_token_is_refused(self):
        """`exp` is UTC; comparing it in the server's local zone measured the offset, not the age."""
        expired = self._refresh_token_for(self.me.id, days=-1)
        with self.assertRaises(auth_api.HTTPException) as caught:
            await auth_api.validate_refresh_token(expired)
        self.assertEqual(caught.exception.status_code, 401)

    async def test_a_token_minted_for_another_database_is_refused(self):
        """Sessions are database-bound; renewal must not be the way around that."""
        foreign = auth_api.create_refresh_token(
            data={"sub": str(self.me.id), "db": f"{self.db}_elsewhere"},
            expires_delta=timedelta(days=1),
        )
        with self.assertRaises(auth_api.HTTPException) as caught:
            await auth_api.validate_refresh_token(foreign)
        self.assertEqual(caught.exception.status_code, 401)

    async def test_a_subject_that_is_not_an_id_is_refused_not_crashed(self):
        """A malformed subject is a 401, never a 500 with a driver error in it."""
        junk = auth_api.create_refresh_token(
            data={"sub": "not-a-user", "db": self.db}, expires_delta=timedelta(days=1),
        )
        with self.assertRaises(auth_api.HTTPException) as caught:
            await auth_api.validate_refresh_token(junk)
        self.assertEqual(caught.exception.status_code, 401)

    async def test_the_renewed_access_token_outlives_the_one_it_replaced(self):
        """A renewal that did not extend anything would just re-run six hours later."""
        before = datetime.utcnow()
        tokens = auth_api.mint_session(self.me.id)
        expires_at = datetime.strptime(tokens["expires_at"], "%Y-%m-%d %H:%M:%S UTC")
        self.assertGreater(
            expires_at,
            before + timedelta(hours=get_config("ACCESS_TOKEN_EXPIRE_HOURS")) - timedelta(minutes=1),
        )


class SilentPageRenewalTest(TestCase):
    """A page must renew a dead session the same way an XHR does.

    `/auth/refresh` only ever helps a caller that can RETRY: the app's HTTP client meets a 401,
    posts to it, and replays the request. A browser navigating to a website or portal page has
    nothing to replay — the page it asked for is already being answered — so the same six hours
    the app rode through invisibly dropped a signed-in visitor to a guest page (a public route
    falls back to the guest user) or to a password prompt (a 401 on an HTML route redirects to
    login), with a fourteen-day refresh cookie sitting unread in the very request that did it.

    So the renewal happens on the request that finds the session dead, for every route.

    Run with:
        ./fullfinity-server -c config.yaml test --module core -k SilentPageRenewal
    """

    async def setUp(self):
        self.env = env_ctx.get()
        self.db = self.env.db_name
        self.me = (await get_model("User").create(
            name="Page Visitor", email="page.visitor@example.com", timezone="UTC"
        ))[0]

    def _dead_session(self):
        """A browser six hours on: the access token is gone from the store, the refresh cookie isn't."""
        tokens = auth_api.mint_session(self.me.id)
        auth_api.get_valkey("auth_valkey").delete(tokens["access_token"])
        auth_api.get_valkey("auth_valkey").delete(
            "session_renewal:" + hashlib.sha256(tokens["refresh_token"].encode()).hexdigest()
        )
        return tokens

    async def test_an_expired_page_request_authenticates_as_the_user(self):
        """The visitor stays signed in — no guest fallback, no login redirect."""
        tokens = self._dead_session()
        request = _request({"access_token": tokens["access_token"],
                            "refresh_token": tokens["refresh_token"]})

        user, user_id, _token = await middleware._authenticate_user(request, required=True)
        self.assertEqual(
            user_id, self.me.id,
            "a dead access token with a live refresh cookie failed to authenticate — this is "
            "the request that showed a signed-in visitor a guest page or a password prompt",
        )
        self.assertEqual(user.id, self.me.id)

    async def test_the_renewed_session_is_handed_back_as_cookies(self):
        """Renewing without setting the cookie renews once per request, forever."""
        tokens = self._dead_session()
        request = _request({"access_token": tokens["access_token"],
                            "refresh_token": tokens["refresh_token"]})
        await middleware._authenticate_user(request, required=True)

        renewed = request.scope.get(auth_api.RENEWED_SESSION_SCOPE_KEY)
        self.assertIsNotNone(
            renewed, "the renewal never reached the scope, so no response can carry it out",
        )
        response = Response()
        auth_api.apply_session_cookies(response, renewed)
        cookies = _set_cookies(response)
        self.assertEqual(
            auth_api.resolve_auth_session(cookies["access_token"], self.db), self.me.id,
            "the cookie handed to the browser does not authenticate",
        )
        self.assertNotEqual(cookies["access_token"], tokens["access_token"])

    async def test_a_public_route_renews_rather_than_falling_back_to_guest(self):
        """`allows_public` never raises, so its failure mode is silent: the page just goes guest."""
        tokens = self._dead_session()
        request = _request({"access_token": tokens["access_token"],
                            "refresh_token": tokens["refresh_token"]})

        user, user_id, _token = await middleware._authenticate_user(request, required=False)
        self.assertEqual(user_id, self.me.id,
                         "a website page fell through to the guest user with a live session in hand")

    async def test_requests_racing_the_same_expiry_share_one_renewal(self):
        """A page load fires several at once; each minting its own would strand all but the last."""
        tokens = self._dead_session()

        def fresh_request():
            return _request({"access_token": tokens["access_token"],
                             "refresh_token": tokens["refresh_token"]})

        first, second = fresh_request(), fresh_request()
        await middleware._authenticate_user(first, required=True)
        await middleware._authenticate_user(second, required=True)

        self.assertEqual(
            first.scope[auth_api.RENEWED_SESSION_SCOPE_KEY]["access_token"],
            second.scope[auth_api.RENEWED_SESSION_SCOPE_KEY]["access_token"],
            "two requests renewed the same session separately — the browser keeps one cookie, "
            "so the other stays registered for six hours with nothing holding it",
        )

    async def test_no_refresh_cookie_is_still_refused(self):
        """Renewal is a live credential being honoured, never a way past not having one."""
        tokens = self._dead_session()
        request = _request({"access_token": tokens["access_token"]})
        with self.assertRaises(auth_api.HTTPException) as caught:
            await middleware._authenticate_user(request, required=True)
        self.assertEqual(caught.exception.status_code, 401)

    async def test_an_expired_refresh_cookie_is_still_refused(self):
        tokens = self._dead_session()
        expired = auth_api.create_refresh_token(
            data={"sub": str(self.me.id), "db": self.db}, expires_delta=timedelta(days=-1),
        )
        request = _request({"access_token": tokens["access_token"], "refresh_token": expired})
        with self.assertRaises(auth_api.HTTPException) as caught:
            await middleware._authenticate_user(request, required=True)
        self.assertEqual(caught.exception.status_code, 401)

    async def test_an_api_key_is_never_renewed_from_the_cookie_jar(self):
        """A key is a credential of its own; answering it as whoever the cookies belong to is not
        a renewal, it is an impersonation."""
        request = _request({"refresh_token": auth_api.create_refresh_token(
            data={"sub": str(self.me.id), "db": self.db}, expires_delta=timedelta(days=1))})
        request.scope["headers"] = list(request.scope["headers"]) + [
            (b"authorization", b"Bearer ff_not_a_real_key")
        ]
        with self.assertRaises(auth_api.HTTPException) as caught:
            await middleware._authenticate_user(request, required=True)
        self.assertEqual(caught.exception.status_code, 401)
