# SPDX-License-Identifier: Apache-2.0
"""
Tests for Meetings module.

Covers:
- Meeting datetime rounding (start_time, end_time defaults)
- end_time = start + 1hr unless a later end is given (editable compute, every path)
- Meeting attendees (M2M Contact via FkMeetingAttendee) and all_day flag

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module meetings -k test_meetings
"""

import re
from datetime import datetime, timedelta, timezone

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.client_notice import client_notices_ctx


class TestMeetingDatetimeRounding(TestCase):
    """Test Meeting.get_start_time() rounding and the end time that follows the start."""

    async def test_start_time_rounds_to_next_30_min(self):
        """14:07 should round up to 14:30."""
        Meeting = get_model("Meeting")
        meeting = await Meeting.new({})

        fake_now = datetime(2026, 3, 15, 14, 7, 22, 123456, tzinfo=timezone.utc)
        start = meeting.get_start_time(_now=fake_now)

        self.assertEqual(start.hour, 14)
        self.assertEqual(start.minute, 30)
        self.assertEqual(start.second, 0)
        self.assertEqual(start.microsecond, 0)

    async def test_start_time_already_on_boundary_unchanged(self):
        """14:00 (already on a 30-min mark) should stay at 14:00."""
        Meeting = get_model("Meeting")
        meeting = await Meeting.new({})

        fake_now = datetime(2026, 3, 15, 14, 0, 0, 0, tzinfo=timezone.utc)
        start = meeting.get_start_time(_now=fake_now)

        self.assertEqual(start.hour, 14)
        self.assertEqual(start.minute, 0)
        self.assertEqual(start.second, 0)
        self.assertEqual(start.microsecond, 0)

    async def test_end_time_default_is_one_hour_after_start(self):
        """A meeting created with no times at all lasts an hour from its default start."""
        Meeting = get_model("Meeting")
        meeting = (await Meeting.create(name="Default Times"))[0]
        meeting = await Meeting.filter(id=meeting.id).first()
        diff = meeting.end_time - meeting.start_time
        self.assertEqual(diff.total_seconds(), 3600.0)

    async def test_api_meeting_with_only_a_start_ends_an_hour_later(self):
        """The end follows the start on every path — a meeting booked through the API with
        only its start gets the hour the form proposes; an end given stands; moving the
        start past the end derives it again."""
        Meeting = get_model("Meeting")
        start = datetime(2026, 3, 15, 10, 0, 0)
        meeting = (await Meeting.create(name="API Start Only", start_time=start))[0]
        meeting = await Meeting.filter(id=meeting.id).first()
        self.assertEqual(meeting.end_time.replace(tzinfo=None), start + timedelta(hours=1))

        given_end = datetime(2026, 3, 15, 12, 30, 0)
        long = (await Meeting.create(name="API Long", start_time=start, end_time=given_end))[0]
        long = await Meeting.filter(id=long.id).first()
        self.assertEqual(long.end_time.replace(tzinfo=None), given_end)

        # A later start that still leaves the end after it keeps the end.
        await long.update(start_time=datetime(2026, 3, 15, 11, 0, 0))
        long = await Meeting.filter(id=long.id).first()
        self.assertEqual(long.end_time.replace(tzinfo=None), given_end)

        # A start past the end makes the range invalid — the end follows again.
        await long.update(start_time=datetime(2026, 3, 15, 14, 0, 0))
        long = await Meeting.filter(id=long.id).first()
        self.assertEqual(long.end_time.replace(tzinfo=None), datetime(2026, 3, 15, 15, 0, 0))

    async def test_on_start_time_change_updates_end_time(self):
        """On the form, a start moved past the end proposes start + 1 hour."""
        Meeting = get_model("Meeting")
        meeting = (await Meeting.create(
            name="UI Effect Time Test",
            start_time=datetime(2026, 3, 14, 9, 0, 0),
            end_time=datetime(2026, 3, 14, 10, 0, 0),
        ))[0]

        # The frontend sends an ISO-format start_time.
        test_start = datetime(2026, 3, 15, 10, 0, 0, tzinfo=timezone.utc)
        on_form = await Meeting.new({"id": meeting.id, "start_time": test_start.isoformat()}, False)
        on_form, changed = await on_form.trigger_ui_effects("start_time")

        end_dt = on_form.end_time
        if isinstance(end_dt, str):
            from dateutil.parser import isoparse

            end_dt = isoparse(end_dt)
        expected_end = test_start + timedelta(hours=1)
        self.assertEqual(end_dt.replace(tzinfo=None), expected_end.replace(tzinfo=None))
        self.assertIn("end_time", changed)


class TestMeetingAttendees(TestCase):
    """Test meeting attendee management (M2M via FkMeetingAttendee) and all_day flag."""

    async def _create_contact(self, name="Meeting Attendee Test"):
        """Helper to create a test contact."""
        Contact = get_model("Contact")
        return await Contact.create(name=name)

    async def test_meeting_attendee_added(self):
        """A single contact can be linked to a meeting via the M2M attendees field."""
        Meeting = get_model("Meeting")
        contact = await self._create_contact("Single Attendee")

        meeting = await Meeting.create(name="Single Attendee Meeting")
        await meeting.update(attendees=[["link", contact.id]])

        await meeting.fetch_related("attendees")
        attendee_ids = {a.id for a in meeting.attendees}
        self.assertIn(contact.id, attendee_ids)
        self.assertEqual(len(meeting.attendees), 1)

    async def test_meeting_multiple_attendees(self):
        """Multiple contacts can be attached as attendees in a single update."""
        Meeting = get_model("Meeting")
        contact1 = await self._create_contact("Multi Attendee A")
        contact2 = await self._create_contact("Multi Attendee B")
        contact3 = await self._create_contact("Multi Attendee C")

        meeting = await Meeting.create(name="Multi Attendee Meeting")
        await meeting.update(
            attendees=[["link", contact1.id], ["link", contact2.id], ["link", contact3.id]],
        )

        await meeting.fetch_related("attendees")
        self.assertEqual(len(meeting.attendees), 3)

        attendee_ids = {a.id for a in meeting.attendees}
        self.assertIn(contact1.id, attendee_ids)
        self.assertIn(contact2.id, attendee_ids)
        self.assertIn(contact3.id, attendee_ids)

    async def test_meeting_all_day_flag(self):
        """The all_day boolean flag is stored and retrievable on a meeting."""
        Meeting = get_model("Meeting")

        meeting = await Meeting.create(
            name="All Day Event",
            all_day=True,
        )
        self.assertTrue(meeting.all_day)

        # Verify the value persists after re-fetching from DB
        refreshed = await Meeting.filter(id=meeting.id).first()
        self.assertTrue(refreshed.all_day)


class TestMeetingVideoLink(TestCase):
    """A meeting marked as a video call gets its link on save, from the company's provider.

    With no calendar connected, Automatic resolves to Jitsi: a room on the company's Jitsi
    server, named at random — never the meeting's id or title, which made the old rooms
    guessable by anyone who knew a meeting's subject.
    """

    async def _meeting(self, **vals):
        start = datetime(2030, 3, 4, 9, 0)
        return (await get_model("Meeting").create(
            name=vals.pop("name", "Sprint Review"), start_time=start,
            end_time=start + timedelta(hours=1), **vals,
        ))[0]

    async def _stored(self, meeting):
        return await get_model("Meeting").filter(id=meeting.id).bypass_cache().first()

    async def test_a_video_call_gets_a_random_jitsi_room_on_save(self):
        first = await self._meeting(video_call=True)
        second = await self._meeting(video_call=True)
        link = (await self._stored(first)).meeting_link
        self.assertTrue(re.fullmatch(r"^https://meet\.jit\.si/[0-9a-f]{24}$", link or ""))
        self.assertNotIn("sprint", link)
        self.assertNotEqual(link, (await self._stored(second)).meeting_link)

    async def test_the_user_is_told_the_new_link(self):
        """The calendar's dialog closes on save, so the link has to come back as a notice —
        with a Copy button carrying exactly the stored link."""
        notices = []
        token = client_notices_ctx.set(notices)
        try:
            meeting = await self._meeting(video_call=True)
        finally:
            client_notices_ctx.reset(token)
        link = (await self._stored(meeting)).meeting_link
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["copy"], link)
        self.assertIn(link, notices[0]["message"])

    async def test_a_link_typed_in_raises_no_notice(self):
        notices = []
        token = client_notices_ctx.set(notices)
        try:
            await self._meeting(video_call=True, meeting_link="https://zoom.example.com/j/123")
        finally:
            client_notices_ctx.reset(token)
        self.assertEqual(notices, [])

    async def test_the_company_jitsi_server_is_used(self):
        await get_model("CompanyConfig").set_value(
            "meeting_jitsi_server", "https://video.example.com/", self.env.company_id,
        )
        meeting = await self._meeting(video_call=True)
        self.assertTrue(re.fullmatch(r"^https://video\.example\.com/[0-9a-f]{24}$", (await self._stored(meeting)).meeting_link or ""))

    async def test_no_link_without_a_video_call(self):
        meeting = await self._meeting()
        self.assertFalse((await self._stored(meeting)).meeting_link)

    async def test_a_link_typed_in_is_kept(self):
        meeting = await self._meeting(video_call=True, meeting_link="https://zoom.example.com/j/123")
        self.assertEqual((await self._stored(meeting)).meeting_link, "https://zoom.example.com/j/123")

    async def test_switching_the_video_call_on_later_creates_the_link(self):
        meeting = await self._meeting()
        await meeting.update(video_call=True)
        self.assertTrue(re.fullmatch(r"^https://meet\.jit\.si/[0-9a-f]{24}$", (await self._stored(meeting)).meeting_link or ""))

    async def test_clearing_a_video_calls_link_creates_a_new_one(self):
        meeting = await self._meeting(video_call=True)
        old = (await self._stored(meeting)).meeting_link
        await meeting.update(meeting_link="")
        new = (await self._stored(meeting)).meeting_link
        self.assertTrue(new)
        self.assertNotEqual(new, old)

    async def test_clearing_a_plain_meetings_link_leaves_it_empty(self):
        meeting = await self._meeting(meeting_link="https://example.com/room")
        await meeting.update(meeting_link="")
        self.assertFalse((await self._stored(meeting)).meeting_link)

    async def test_a_chosen_provider_that_is_not_installed_is_refused(self):
        meeting = await self._meeting()
        with self.assertRaises(UserError):
            await meeting._create_video_link("Video Provider That Is Not Installed")


class TestMeetingRsvp(TestCase):
    """Per-attendee RSVP status + response counts."""

    async def test_set_status_and_counts(self):
        Meeting = get_model("Meeting")
        Contact = get_model("Contact")

        a = await Contact.create(name="RSVP Alice")
        b = await Contact.create(name="RSVP Bob")
        meeting = await Meeting.create(name="RSVP Meeting")
        await meeting.update(attendees=[["link", a.id], ["link", b.id]])

        await meeting.set_attendee_status(a, "Accepted")
        await meeting.set_attendee_status(b, "Declined")

        # No compute to invoke: the field is an `aggregate=`, so reading the record IS the query.
        meeting = await Meeting.filter(id=meeting.id).first()
        self.assertEqual(meeting.accepted_count, 1)
        self.assertEqual(meeting.declined_count, 1)

    async def test_invalid_status_rejected(self):
        Meeting = get_model("Meeting")
        Contact = get_model("Contact")
        c = await Contact.create(name="RSVP Carol")
        meeting = await Meeting.create(name="RSVP Reject Meeting")
        await meeting.update(attendees=[["link", c.id]])
        with self.assertRaises(Exception):
            await meeting.set_attendee_status(c, "Maybe")


class TestMeetingReminders(TestCase):
    """Reminder cron fires once for meetings inside their reminder window."""

    async def test_reminder_marks_sent_within_window(self):
        Meeting = get_model("Meeting")

        soon = datetime.now(timezone.utc) + timedelta(minutes=10)
        due = await Meeting.create(
            name="Imminent Meeting",
            start_time=soon,
            reminder_minutes=15,
        )
        far = await Meeting.create(
            name="Far Meeting",
            start_time=datetime.now(timezone.utc) + timedelta(days=2),
            reminder_minutes=15,
        )

        await Meeting.cron_send_reminders()

        due = await Meeting.filter(id=due.id).first()
        far = await Meeting.filter(id=far.id).first()
        self.assertTrue(due.reminder_sent)  # within 15-min window
        self.assertFalse(far.reminder_sent)  # 2 days out, not yet

    async def test_rescheduling_rearms_a_sent_reminder(self):
        """A meeting moved after its reminder went out is reminded about again — before, the
        "sent" flag stayed set and the new date got no reminder at all. Saving the same start
        back does not re-arm it (that would send a second reminder for the same meeting)."""
        Meeting = get_model("Meeting")
        start = datetime.now(timezone.utc) + timedelta(minutes=10)
        meeting = (await Meeting.create(name="Moved Meeting", start_time=start, reminder_minutes=15))[0]
        await Meeting.cron_send_reminders()
        meeting = await Meeting.filter(id=meeting.id).first()
        self.assertTrue(meeting.reminder_sent)

        await meeting.update(start_time=meeting.start_time)
        meeting = await Meeting.filter(id=meeting.id).first()
        self.assertTrue(meeting.reminder_sent, "an unchanged start must not re-arm the reminder")

        await meeting.update(start_time=start + timedelta(days=1))
        meeting = await Meeting.filter(id=meeting.id).first()
        self.assertFalse(meeting.reminder_sent, "a new start time needs its own reminder")

    async def test_the_meeting_form_lets_you_set_a_reminder(self):
        """The reminder was only settable through the API: the form had no field for it."""
        view = await get_model("UiView").filter(identifier="meeting_form_view").first()
        names = set()

        def walk(node):
            if isinstance(node, dict):
                if node.get("type") == "field":
                    names.add(node.get("name"))
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)

        walk(view.arch)
        for field in ("reminder_minutes", "all_day", "organizer"):
            self.assertIn(field, names)
