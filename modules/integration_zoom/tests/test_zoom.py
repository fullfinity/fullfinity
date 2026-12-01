# SPDX-License-Identifier: Apache-2.0
"""Zoom as a video provider, end to end against a mocked Zoom.

Pins: a video call gets ONE Zoom meeting, created in the organizer's own account with the
meeting's topic, UTC start and duration, and its join link becomes the meeting's link; a new
time is sent to that Zoom meeting and deleting the meeting deletes it; a meeting deleted in
Zoom, or a refused create, reads as a sentence. The consent flow stores the tokens (and the
Zoom user a deauthorization will name) only on the user who started it, sends the PKCE
verifier and authenticates the client as Zoom asks; a refused refresh forgets the connection.
The deauthorization notice is refused unless signed with the app's Secret Token and fresh.

    ./fullfinity-server -c config.yaml test --module integration_zoom
"""

import base64
import hashlib
import hmac
import json
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.testing import TestCase

# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.modules.integration_zoom.models import _zoom
from fullfinity.modules.integration_zoom.routes.zoom import handle_zoom_notice, zoom_signature

_JOIN = "https://zoom.us/j/85746065432?pwd=abc"


def _mock_http(handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    return patch.object(_zoom.httpx, "AsyncClient", factory)


def _future(days=10, hour=9):
    day = datetime.now(timezone.utc) + timedelta(days=days)
    return day.replace(hour=hour, minute=0, second=0, microsecond=0, tzinfo=None)


class _ZoomCase(TestCase):
    async def setUp(self):
        await super().setUp()
        integ = await get_model("Integration").filter(identifier="integration_zoom").first()
        if integ is None:
            self.skipTest("the Zoom integration record is not seeded")
        await integ.update(zoom_client_id="zoom-client", zoom_client_secret="zoom-secret",
                           zoom_webhook_secret="whsec")
        self.integ = integ
        self.user = await self._user()
        self.act_as(self.user)

    async def _user(self):
        tag = uuid.uuid4().hex[:6]
        return (await get_model("User").create(name=f"Z {tag}", email=f"z{tag}@example.com"))[0]

    async def _connect(self, user=None):
        user = user or self.user
        await user.update(
            zoom_access_token="zoom-at", zoom_refresh_token="zoom-rt",
            zoom_token_expiry=datetime.now(timezone.utc) + timedelta(hours=1), zoom_user_id="zu_1",
        )

    async def _stored(self, model, record_id):
        return await get_model(model).filter(id=record_id).bypass_cache().first()


class ZoomVideoLinkTest(_ZoomCase):

    async def setUp(self):
        await super().setUp()
        await self._connect()

    async def _video_meeting(self, handler, **vals):
        start = vals.pop("start_time", _future())
        with _mock_http(handler):
            return (await get_model("Meeting").create(
                name=vals.pop("name", "Quarterly Review"), start_time=start,
                end_time=start + timedelta(minutes=45), video_call=True, **vals,
            ))[0]

    def _created(self, calls):
        def handler(request):
            calls.append((request.method, request.url.path, json.loads(request.content or b"{}"),
                          request.headers.get("authorization")))
            if request.method == "POST":
                return httpx.Response(201, json={"id": 85746065432, "join_url": _JOIN})
            return httpx.Response(204)
        return handler

    async def test_a_video_call_gets_a_zoom_meeting_in_the_organizers_account(self):
        calls = []
        start = _future()
        meeting = await self._video_meeting(self._created(calls), start_time=start)
        self.assertEqual([(m, p) for m, p, *_ in calls], [("POST", "/v2/users/me/meetings")])
        _m, _p, body, auth = calls[0]
        self.assertEqual(auth, "Bearer zoom-at")
        self.assertEqual(body["topic"], "Quarterly Review")
        self.assertEqual(body["type"], 2)
        self.assertEqual(body["start_time"], start.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(body["duration"], 45)
        fresh = await self._stored("Meeting", meeting.id)
        self.assertEqual(fresh.meeting_link, _JOIN)
        self.assertEqual(fresh.zoom_meeting_id, "85746065432")
        self.assertEqual(fresh.zoom_host_id, self.user.id)

    async def test_a_new_time_is_sent_to_zoom(self):
        calls = []
        meeting = await self._video_meeting(self._created(calls))
        later = _future(days=12, hour=14)
        with _mock_http(self._created(calls)):
            await meeting.update(start_time=later, end_time=later + timedelta(hours=1))
        patches = [(p, body) for m, p, body, _a in calls if m == "PATCH"]
        self.assertTrue(patches)
        path, body = patches[-1]
        self.assertEqual(path, "/v2/meetings/85746065432")
        self.assertEqual(body["start_time"], later.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual(body["duration"], 60)

    async def test_deleting_the_meeting_deletes_the_zoom_meeting(self):
        calls = []
        meeting = await self._video_meeting(self._created(calls))
        with _mock_http(self._created(calls)):
            await meeting.delete()
        self.assertIn(("DELETE", "/v2/meetings/85746065432"), [(m, p) for m, p, *_ in calls])

    async def test_a_refused_create_is_a_readable_error(self):
        def handler(request):
            return httpx.Response(400, json={"code": 300, "message": "Invalid meeting start time."})

        with self.assertRaises(UserError) as caught:
            await self._video_meeting(handler)
        self.assertIn("Invalid meeting start time.", str(caught.exception))

    async def test_a_zoom_meeting_deleted_in_zoom_is_a_readable_error(self):
        meeting = await self._video_meeting(self._created([]))

        def gone(request):
            return httpx.Response(404, json={"code": 3001, "message": "Meeting does not exist: 85746065432."})

        later = _future(days=14)
        with _mock_http(gone), self.assertRaises(UserError) as caught:
            await meeting.update(start_time=later, end_time=later + timedelta(hours=1))
        self.assertIn("deleted in Zoom", str(caught.exception))

    async def test_choosing_zoom_without_a_connection_is_refused(self):
        await get_model("CompanyConfig").set_value("meeting_video_provider", "Zoom", self.env.company_id)
        await self.user.update(zoom_access_token=None, zoom_refresh_token=None, zoom_token_expiry=None)

        def handler(request):
            raise AssertionError("no Zoom call expected for an unconnected organizer")

        with self.assertRaises(UserError):
            await self._video_meeting(handler)


class ZoomConnectTest(_ZoomCase):

    async def _start(self):
        url = await _zoom.start_zoom_connect(self.integ)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        return query["state"][0]

    async def test_callback_stores_tokens_and_zoom_user_on_this_user(self):
        state = await self._start()
        seen = {}

        def handler(request):
            if request.url.path == "/oauth/token":
                seen["auth"] = request.headers.get("authorization")
                seen["form"] = urllib.parse.parse_qs(request.content.decode())
                return httpx.Response(200, json={"access_token": "new-at", "refresh_token": "new-rt",
                                                 "expires_in": 3600, "token_type": "bearer"})
            if request.url.path == "/v2/users/me":
                return httpx.Response(200, json={"id": "zu_42", "account_id": "acct"})
            raise AssertionError(f"unexpected call {request.url}")

        with _mock_http(handler):
            await _zoom.complete_zoom_connect("the-code", state)
        expected = "Basic " + base64.b64encode(b"zoom-client:zoom-secret").decode()
        self.assertEqual(seen["auth"], expected)
        self.assertEqual(seen["form"]["grant_type"], ["authorization_code"])
        self.assertTrue(seen["form"]["code_verifier"][0])
        fresh = await self._stored("User", self.user.id)
        self.assertEqual(fresh.zoom_access_token, "new-at")
        self.assertEqual(fresh.zoom_refresh_token, "new-rt")
        self.assertEqual(fresh.zoom_user_id, "zu_42")

    async def test_state_started_by_another_user_is_rejected(self):
        state = await self._start()
        self.act_as(await self._user())

        def handler(request):
            raise AssertionError("no token exchange for someone else's state")

        with _mock_http(handler), self.assertRaises(UserError):
            await _zoom.complete_zoom_connect("the-code", state)

    async def test_a_refused_refresh_forgets_the_connection(self):
        await self.user.update(zoom_access_token="old", zoom_refresh_token="revoked",
                               zoom_token_expiry=datetime.now(timezone.utc) - timedelta(minutes=5))
        user = await self._stored("User", self.user.id)

        def handler(request):
            return httpx.Response(400, json={"reason": "Invalid Token!", "error": "invalid_grant"})

        with _mock_http(handler):
            self.assertIsNone(await _zoom.resolve_zoom_token(user))
        fresh = await self._stored("User", self.user.id)
        self.assertFalse(fresh.zoom_refresh_token)

    async def test_a_refresh_keeps_the_newest_refresh_token(self):
        await self.user.update(zoom_access_token="old", zoom_refresh_token="rt-1",
                               zoom_token_expiry=datetime.now(timezone.utc) - timedelta(minutes=5))
        user = await self._stored("User", self.user.id)

        def handler(request):
            return httpx.Response(200, json={"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 3600})

        with _mock_http(handler):
            self.assertEqual(await _zoom.resolve_zoom_token(user), "at-2")
        self.assertEqual((await self._stored("User", self.user.id)).zoom_refresh_token, "rt-2")


class ZoomDeauthorizeTest(_ZoomCase):

    def _signed(self, event, secret="whsec", timestamp=None):
        body = json.dumps(event).encode()
        timestamp = str(timestamp or int(time.time()))
        return {"x-zm-request-timestamp": timestamp,
                "x-zm-signature": zoom_signature(secret, timestamp, body)}, body

    async def test_deauthorization_forgets_the_connection(self):
        await self._connect()
        headers, body = self._signed({"event": "app_deauthorized", "payload": {
            "user_id": "zu_1", "account_id": "acct", "client_id": "zoom-client"}})
        status, _ = await handle_zoom_notice(headers, body)
        self.assertEqual(status, 200)
        fresh = await self._stored("User", self.user.id)
        self.assertFalse(fresh.zoom_refresh_token)
        self.assertFalse(fresh.zoom_user_id)

    async def test_forged_signature_is_refused(self):
        await self._connect()
        headers, body = self._signed({"event": "app_deauthorized", "payload": {"user_id": "zu_1"}},
                                     secret="not-the-secret")
        status, _ = await handle_zoom_notice(headers, body)
        self.assertEqual(status, 401)
        self.assertEqual((await self._stored("User", self.user.id)).zoom_refresh_token, "zoom-rt")

    async def test_a_stale_timestamp_is_refused(self):
        await self._connect()
        headers, body = self._signed({"event": "app_deauthorized", "payload": {"user_id": "zu_1"}},
                                     timestamp=int(time.time()) - 3600)
        status, _ = await handle_zoom_notice(headers, body)
        self.assertEqual(status, 401)

    async def test_url_validation_answers_with_the_hmac(self):
        headers, body = self._signed({"event": "endpoint.url_validation", "payload": {"plainToken": "abc"}})
        status, content = await handle_zoom_notice(headers, body)
        self.assertEqual(status, 200)
        self.assertEqual(content["encryptedToken"],
                         hmac.new(b"whsec", b"abc", hashlib.sha256).hexdigest())
