# SPDX-License-Identifier: Apache-2.0
"""The Google consent flows and Calendar sync end to end against a mocked Google.

Pins that the OAuth `state` is single-use, bound to the user who started it, and opaque (no
record or user ids in the URL — they used to be, so any signed-in user could aim a consent at
a colleague's account or a company mail server); that the code exchange sends the PKCE
verifier and stores tokens where the server-side state says; that a refused exchange reads
as a sentence rather than Google's body; and that Calendar push and the incremental pull
(sync token, pagination, cancellations, 410 resync) do what they claim.

    ./fullfinity-server -c config.yaml test --module integration_google -k connect_flow
"""

import base64
import hashlib
import json
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError

from fullfinity.modules.integration_google.models import _google
from fullfinity.modules.integration_google.models._oauth_state import issue_state, consume_state


def _mock_http(handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    return patch.object(_google.httpx, "AsyncClient", factory)


def _query(url):
    return urllib.parse.parse_qs(urllib.parse.urlparse(url).query)


class GoogleConnectFlowTest(TestCase):
    async def setUp(self):
        await super().setUp()
        integ = await get_model("Integration").filter(identifier="integration_google").first()
        if integ is None:
            self.skipTest("the Google integration record is not seeded")
        await integ.update(google_client_id="gid.apps.googleusercontent.com", google_client_secret="gsecret")
        self.integ = integ
        self.user = await self._user()
        self.act_as(self.user)

    async def _user(self):
        tag = uuid.uuid4().hex[:6]
        return (await get_model("User").create(name=f"G {tag}", email=f"g{tag}@example.com"))[0]

    async def _connected_user(self):
        await self.user.update(
            google_access_token="cal-at",
            google_refresh_token="cal-rt",
            google_token_expiry=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        return await get_model("User").filter(id=self.user.id).bypass_cache().first()

    # --- state --------------------------------------------------------------------------

    async def test_state_is_single_use(self):
        state, _ = await issue_state("calendar")
        await consume_state("calendar", state)
        with self.assertRaises(UserError):
            await consume_state("calendar", state)

    async def test_forged_state_is_rejected(self):
        # The old state was "<url>&user_id=<n>": that string must now mean nothing.
        with self.assertRaises(UserError):
            await consume_state("calendar", f"https://erp.example.com/app#user_id={self.user.id}")

    async def test_state_started_by_another_user_is_rejected(self):
        state, _ = await issue_state("calendar")
        self.act_as(await self._user())
        with self.assertRaises(UserError):
            await consume_state("calendar", state)

    async def test_mail_consent_url_is_opaque_and_uses_pkce(self):
        result = await self.integ.action_connect_google_mailbox()
        query = _query(result["url"])
        self.assertNotIn("record_id", query["state"][0])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(query["access_type"], ["offline"])
        self.assertEqual(query["scope"], ["https://mail.google.com/"])

    # --- mail ---------------------------------------------------------------------------

    async def test_mail_callback_exchanges_code_and_stores_tokens(self):
        result = await self.integ.action_connect_google_mailbox()
        query = _query(result["url"])
        seen = {}

        def handler(request):
            if request.url.host == "oauth2.googleapis.com":
                seen["form"] = dict(urllib.parse.parse_qsl(request.content.decode()))
                return httpx.Response(200, json={"access_token": "at-1", "refresh_token": "rt-1", "expires_in": 3599})
            return httpx.Response(200, json={"emailAddress": "sales@example.com"})

        with _mock_http(handler):
            await _google.complete_mail_connect("auth-code", query["state"][0])

        verifier = seen["form"]["code_verifier"]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(challenge, query["code_challenge"][0])
        self.assertEqual(seen["form"]["grant_type"], "authorization_code")
        for model in ("OutgoingMailServer", "IncomingMailServer"):
            server = await get_model(model).filter(auth_type="Gmail").order_by("id DESC").bypass_cache().first()
            self.assertEqual(server.oauth_refresh_token, "rt-1")
            self.assertEqual(server.name, "sales@example.com")

    async def test_refused_exchange_is_a_readable_error(self):
        result = await self.integ.action_connect_google_mailbox()
        state = _query(result["url"])["state"][0]

        def handler(request):
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "Bad Request"})

        with _mock_http(handler), self.assertRaises(UserError) as caught:
            await _google.complete_mail_connect("auth-code", state)
        self.assertIn("Connect it again", str(caught.exception))
        self.assertNotIn("Bad Request", str(caught.exception))

    async def test_unreachable_google_is_a_readable_error(self):
        result = await self.integ.action_connect_google_mailbox()
        state = _query(result["url"])["state"][0]

        def handler(request):
            raise httpx.ConnectTimeout("timed out", request=request)

        with _mock_http(handler), self.assertRaises(UserError):
            await _google.complete_mail_connect("auth-code", state)

    # --- calendar -----------------------------------------------------------------------

    async def test_calendar_callback_stores_tokens_on_the_signed_in_user(self):
        url = await _google.start_calendar_connect(self.integ, "https://erp.example.com/app/profile")
        state = _query(url)["state"][0]

        def handler(request):
            return httpx.Response(200, json={"access_token": "c-at", "refresh_token": "c-rt", "expires_in": 3600})

        with _mock_http(handler):
            self.assertEqual(await _google.complete_calendar_connect("code", state), "/app/profile")
        user = await get_model("User").filter(id=self.user.id).bypass_cache().first()
        self.assertEqual(user.google_refresh_token, "c-rt")
        self.assertIsNotNone(user.google_token_expiry)

    async def test_expired_token_is_refreshed_from_the_stored_expiry(self):
        await self.user.update(google_access_token="old", google_refresh_token="rt",
                               google_token_expiry=datetime.now(timezone.utc) - timedelta(minutes=1))
        user = await get_model("User").filter(id=self.user.id).bypass_cache().first()

        def handler(request):
            return httpx.Response(200, json={"access_token": "fresh", "expires_in": 3600})

        with _mock_http(handler):
            self.assertEqual(await _google.resolve_calendar_token(user), "fresh")

    async def test_a_video_call_gets_its_meet_link_from_one_event(self):
        """Automatic + a connected organizer = Google Meet. The event is created ONCE — when
        the link is made, before the invitations — and the calendar push that follows on
        create sees it is already mirrored instead of creating a second event."""
        await self._connected_user()
        calls = []

        def handler(request):
            calls.append((request.method, str(request.url), json.loads(request.content or b"{}")))
            return httpx.Response(200, json={"id": "evt1", "hangoutLink": "https://meet.google.com/abc-defg-hij"})

        start = datetime(2026, 12, 1, 9, 0)
        with _mock_http(handler):
            meeting = (await get_model("Meeting").create(
                name="Kickoff", start_time=start, end_time=start + timedelta(hours=1), video_call=True,
            ))[0]
        self.assertEqual([method for method, *_ in calls], ["POST"])
        _method, url, body = calls[0]
        self.assertIn("/calendar/v3/calendars/primary/events", url)
        self.assertIn("conferenceDataVersion=1", url)
        self.assertEqual(body["start"], {"dateTime": "2026-12-01T09:00:00Z"})
        self.assertIn("createRequest", body["conferenceData"])
        fresh = await get_model("Meeting").filter(id=meeting.id).bypass_cache().first()
        self.assertEqual(fresh.meeting_link, "https://meet.google.com/abc-defg-hij")
        mapping = await get_model("IntegrationMapper").filter(integration=self.integ, local_id=str(meeting.id)).first()
        self.assertEqual(mapping.remote_id, "evt1")

    async def test_a_plain_meeting_asks_google_for_no_conference(self):
        await self._connected_user()
        calls = []

        def handler(request):
            calls.append(str(request.url))
            return httpx.Response(200, json={"id": "evt2"})

        start = datetime(2026, 12, 1, 11, 0)
        with _mock_http(handler):
            meeting = (await get_model("Meeting").create(
                name="No video", start_time=start, end_time=start + timedelta(hours=1),
            ))[0]
        self.assertEqual(len(calls), 1)
        self.assertIn("conferenceDataVersion=0", calls[0])
        fresh = await get_model("Meeting").filter(id=meeting.id).bypass_cache().first()
        self.assertFalse(fresh.meeting_link)

    async def test_automatic_without_a_connection_falls_back_to_jitsi(self):
        def handler(request):
            raise AssertionError("no Google call expected for an unconnected user")

        start = datetime(2026, 12, 3, 9, 0)
        with _mock_http(handler):
            meeting = (await get_model("Meeting").create(
                name="Jitsi", start_time=start, end_time=start + timedelta(hours=1), video_call=True,
            ))[0]
        fresh = await get_model("Meeting").filter(id=meeting.id).bypass_cache().first()
        self.assertTrue(fresh.meeting_link.startswith("https://meet.jit.si/"))

    async def test_choosing_google_meet_without_a_connection_is_refused(self):
        """Choosing one provider is a promise every organizer can keep — a meeting whose
        organizer has not connected Google is refused, not silently given another link."""
        await get_model("CompanyConfig").set_value("meeting_video_provider", "Google Meet", self.env.company_id)
        start = datetime(2026, 12, 4, 9, 0)
        with self.assertRaises(UserError):
            await get_model("Meeting").create(
                name="Meet", start_time=start, end_time=start + timedelta(hours=1), video_call=True,
            )

    async def test_rejected_push_is_a_readable_error(self):
        await self._connected_user()

        def handler(request):
            return httpx.Response(400, json={"error": {"code": 400, "message": "The specified time range is empty.",
                                                       "errors": [{"reason": "timeRangeEmpty"}]}})

        start = datetime(2026, 12, 1, 9, 0)
        with _mock_http(handler), self.assertRaises(UserError) as caught:
            await get_model("Meeting").create(name="Bad", start_time=start, end_time=start + timedelta(hours=1))
        self.assertIn("The specified time range is empty.", str(caught.exception))

    async def test_meeting_create_without_a_connection_does_not_call_google(self):
        def handler(request):
            raise AssertionError("no Google call expected for an unconnected user")

        start = datetime(2026, 12, 2, 9, 0)
        with _mock_http(handler):
            meeting = await get_model("Meeting").create(name="Local only", start_time=start, end_time=start + timedelta(hours=1))
        self.assertTrue(meeting[0].id)

    async def test_pull_follows_pages_applies_cancellations_and_keeps_the_sync_token(self):
        user = await self._connected_user()
        Meeting = get_model("Meeting")
        doomed = (await Meeting.create(ctx={"from_google": True}, name="Old", start_time=datetime(2026, 12, 3, 9),
                                       end_time=datetime(2026, 12, 3, 10)))[0]
        await get_model("IntegrationMapper").create(local_id=str(doomed.id), remote_id="gone1", model="Meeting",
                                                    integration=self.integ.id)
        requests = []

        def handler(request):
            params = dict(request.url.params)
            requests.append(params)
            if "pageToken" not in params:
                return httpx.Response(200, json={"items": [
                    {"id": "new1", "status": "confirmed", "summary": "Board review",
                     "start": {"dateTime": "2026-12-04T10:00:00+01:00"}, "end": {"dateTime": "2026-12-04T11:00:00+01:00"},
                     "attendees": [{"email": "pat.pull@example.com", "displayName": "Pat"}]},
                ], "nextPageToken": "p2"})
            return httpx.Response(200, json={"items": [{"id": "gone1", "status": "cancelled"}],
                                             "nextSyncToken": "sync-1"})

        with _mock_http(handler):
            await Meeting.sync_google_calendar(user=user, auth_redirect=False)

        self.assertIn("timeMin", requests[0])
        self.assertEqual(requests[1]["pageToken"], "p2")
        mapping = await get_model("IntegrationMapper").filter(integration=self.integ, remote_id="new1").first()
        pulled = await Meeting.filter(id=int(mapping.local_id)).first()
        self.assertEqual(pulled.name, "Board review")
        self.assertEqual(pulled.start_time.replace(tzinfo=None), datetime(2026, 12, 4, 9, 0))
        self.assertIsNone(await Meeting.filter(id=doomed.id).first())
        user = await get_model("User").filter(id=user.id).bypass_cache().first()
        self.assertEqual(user.google_calendar_sync_token, "sync-1")

    async def test_expired_sync_token_falls_back_to_a_full_sync(self):
        user = await self._connected_user()
        await user.update(google_calendar_sync_token="stale")
        user = await get_model("User").filter(id=user.id).bypass_cache().first()
        requests = []

        def handler(request):
            params = dict(request.url.params)
            requests.append(params)
            if params.get("syncToken") == "stale":
                return httpx.Response(410, json={"error": {"code": 410, "message": "Sync token is no longer valid."}})
            return httpx.Response(200, json={"items": [], "nextSyncToken": "sync-2"})

        with _mock_http(handler):
            await get_model("Meeting").sync_google_calendar(user=user, auth_redirect=False)
        self.assertNotIn("syncToken", requests[1])
        user = await get_model("User").filter(id=user.id).bypass_cache().first()
        self.assertEqual(user.google_calendar_sync_token, "sync-2")

    async def test_rate_limit_is_retried(self):
        from fullfinity.modules.integration_google.models.calendar import gcal

        calls = []

        def handler(request):
            calls.append(1)
            if len(calls) == 1:
                return httpx.Response(403, headers={"Retry-After": "0.01"}, json={
                    "error": {"code": 403, "errors": [{"reason": "rateLimitExceeded"}], "message": "Rate Limit Exceeded"}})
            return httpx.Response(200, json={"items": []})

        with _mock_http(handler):
            status, _ = await gcal("GET", "/calendars/primary/events", "token")
        self.assertEqual(status, 200)
        self.assertEqual(len(calls), 2)
