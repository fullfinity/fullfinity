# SPDX-License-Identifier: Apache-2.0
"""Microsoft 365 Outlook calendar sync tests (non-network paths).

Cover the field surface (per-user Graph tokens on User, Teams as a video provider),
the Graph payload/parse helpers, and the token-cache logic. The live Graph calls (event
CRUD, delta pull, getSchedule) are not exercised here (no live credentials).

Run with:
    ./fullfinity-server -c config.yaml test --module integration_microsoft365 -k calendar
"""

from datetime import datetime, timezone, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx

from fullfinity.modules.integration_microsoft365.models._graph import (
    build_event_body,
    parse_graph_dt,
    _iso_utc,
    resolve_user_token,
    CALENDAR_SCOPES,
)


class TestMicrosoftCalendar(TestCase):
    async def test_user_has_graph_token_fields(self):
        User = get_model("User")
        for f in (
            "microsoft_access_token",
            "microsoft_refresh_token",
            "microsoft_calendar_token_expiry",
            "microsoft_calendar_delta_link",
        ):
            self.assertIn(f, User._fields)

    async def test_teams_is_a_video_provider(self):
        field = get_model("Configuration")._fields["meeting_video_provider"]
        self.assertIn("Microsoft Teams", field.choices)

    async def test_calendar_scopes_are_graph_not_outlook(self):
        # Calendar tokens are a different resource audience than the Outlook mail scopes.
        self.assertIn("https://graph.microsoft.com/Calendars.ReadWrite", CALENDAR_SCOPES)
        self.assertIn("offline_access", CALENDAR_SCOPES)
        self.assertNotIn("outlook.office365.com", CALENDAR_SCOPES)

    async def test_iso_utc_strips_offset(self):
        aware = datetime(2026, 7, 17, 10, 0, tzinfo=timezone(timedelta(hours=2)))
        self.assertEqual(_iso_utc(aware), "2026-07-17T08:00:00")  # 10:00 +02:00 -> 08:00 UTC

    async def test_parse_graph_dt_utc(self):
        d = parse_graph_dt({"dateTime": "2026-07-17T10:00:00.0000000", "timeZone": "UTC"})
        self.assertEqual(d, datetime(2026, 7, 17, 10, 0, 0))
        self.assertIsNone(d.tzinfo)
        self.assertIsNone(parse_graph_dt(None))

    async def test_build_event_body(self):
        body = build_event_body(
            "Standup",
            "Daily sync",
            datetime(2026, 7, 17, 9, 0, tzinfo=timezone.utc),
            datetime(2026, 7, 17, 9, 30, tzinfo=timezone.utc),
            [{"name": "Alice", "email": "alice@contoso.com"}, {"email": "bob@contoso.com"}],
            location="Room 1",
            teams=True,
        )
        self.assertEqual(body["subject"], "Standup")
        self.assertEqual(body["start"], {"dateTime": "2026-07-17T09:00:00", "timeZone": "UTC"})
        self.assertEqual(body["location"]["displayName"], "Room 1")
        self.assertTrue(body["isOnlineMeeting"])
        self.assertEqual(body["onlineMeetingProvider"], "teamsForBusiness")
        self.assertEqual(len(body["attendees"]), 2)
        self.assertEqual(body["attendees"][0]["emailAddress"]["address"], "alice@contoso.com")
        # An attendee with no name falls back to the email as the display name.
        self.assertEqual(body["attendees"][1]["emailAddress"]["name"], "bob@contoso.com")

    async def _user(self, **vals):
        import uuid

        return (
            await get_model("User").create(
                name=f"Cal {uuid.uuid4().hex[:4]}", email=f"cal{uuid.uuid4().hex[:6]}@x.io", **vals
            )
        )[0]

    async def test_resolve_token_cached_when_valid(self):
        user = await self._user(
            microsoft_access_token="cached-graph-token",
            microsoft_refresh_token="refresh-graph",
            microsoft_calendar_token_expiry=datetime.now(timezone.utc) + timedelta(hours=1),
        )
        self.assertEqual(await resolve_user_token(user), "cached-graph-token")

    async def test_resolve_token_none_without_refresh(self):
        user = await self._user()
        self.assertIsNone(await resolve_user_token(user))

    async def test_graph_token_encrypted_at_rest(self):
        user = await self._user(microsoft_refresh_token="graph-refresh-secret")
        raw = await env_ctx.get().conn.fetchval(
            "SELECT microsoft_refresh_token FROM sysuser WHERE id = $1", user.id
        )
        self.assertTrue((raw or "").startswith("enc:v1:"))
        self.assertNotIn("graph-refresh-secret", raw or "")
        fetched = await get_model("User").filter(id=user.id).bypass_cache().first()
        self.assertEqual(fetched.microsoft_refresh_token, "graph-refresh-secret")


class TestTeamsVideoLink(TestCase):
    """A video call whose organizer has connected Outlook gets a Teams link, from ONE event:
    created when the link is made (before the invitations), and not again by the calendar
    push that follows on create."""

    async def setUp(self):
        await super().setUp()
        integ = await get_model("Integration").filter(identifier="integration_microsoft365").first()
        if integ is None:
            self.skipTest("the Microsoft 365 integration record is not seeded")
        await integ.update(microsoft_client_id="ms-client", microsoft_client_secret="ms-secret")
        import uuid

        self.user = (await get_model("User").create(
            name=f"Teams {uuid.uuid4().hex[:4]}", email=f"teams{uuid.uuid4().hex[:6]}@x.io",
            microsoft_access_token="graph-token", microsoft_refresh_token="graph-refresh",
            microsoft_calendar_token_expiry=datetime.now(timezone.utc) + timedelta(hours=1),
        ))[0]
        self.act_as(self.user)

    async def test_automatic_makes_one_teams_event(self):
        from unittest.mock import AsyncMock, patch

        graph = AsyncMock(return_value=(201, {
            "id": "evt-teams", "onlineMeeting": {"joinUrl": "https://teams.microsoft.com/l/meetup-join/abc"},
        }))
        start = datetime(2026, 12, 1, 9, 0)
        with patch("fullfinity.modules.integration_microsoft365.models.calendar._graph", graph):
            meeting = (await get_model("Meeting").create(
                name="Teams call", start_time=start, end_time=start + timedelta(hours=1), video_call=True,
            ))[0]
        self.assertEqual(graph.await_count, 1)
        method, path = graph.await_args.args[:2]
        self.assertEqual((method, path), ("POST", "/me/events"))
        self.assertTrue(graph.await_args.kwargs["json_body"]["isOnlineMeeting"])
        fresh = await get_model("Meeting").filter(id=meeting.id).bypass_cache().first()
        self.assertEqual(fresh.meeting_link, "https://teams.microsoft.com/l/meetup-join/abc")

    async def test_no_teams_link_returned_is_a_readable_error(self):
        from unittest.mock import AsyncMock, patch

        from fullfinity.engine.exceptions import UserError

        await get_model("CompanyConfig").set_value("meeting_video_provider", "Microsoft Teams", self.env.company_id)
        graph = AsyncMock(return_value=(201, {"id": "evt-personal"}))
        start = datetime(2026, 12, 2, 9, 0)
        with patch("fullfinity.modules.integration_microsoft365.models.calendar._graph", graph), \
                self.assertRaises(UserError):
            await get_model("Meeting").create(
                name="Personal account", start_time=start, end_time=start + timedelta(hours=1), video_call=True,
            )
