"""
Tests for Meetings module.

Covers:
- Meeting datetime rounding (start_time, end_time defaults)
- UI effect: compute_end_time sets end_time = start + 1hr on start_time change
- Meeting attendees (M2M Contact via FkMeetingAttendee) and all_day flag

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module meetings -k test_meetings
"""

from datetime import datetime, timedelta, timezone

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestMeetingDatetimeRounding(TestCase):
    """Test Meeting.get_start_time() and get_end_time() rounding logic."""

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
        """get_end_time() should be exactly 1 hour after get_start_time()
        when both are computed from the same frozen time.
        """
        Meeting = get_model("Meeting")
        meeting = await Meeting.new({})

        # Use a time already on a boundary so rounding is deterministic
        fake_now = datetime(2026, 3, 15, 10, 0, 0, 0, tzinfo=timezone.utc)
        start = meeting.get_start_time(_now=fake_now)
        end = meeting.get_end_time(_now=fake_now)

        diff = end - start
        self.assertEqual(diff.total_seconds(), 3600.0)

    async def test_on_start_time_change_updates_end_time(self):
        """UI effect compute_end_time defaults end_time to start_time + 1 hour when
        the end is empty (a valid existing end is preserved — covered separately)."""
        Meeting = get_model("Meeting")

        meeting = await Meeting.create(name="UI Effect Time Test")

        # Simulate the frontend sending an ISO-format start_time with no end set yet.
        test_start = datetime(2026, 3, 15, 10, 0, 0, tzinfo=timezone.utc)
        meeting.start_time = test_start.isoformat()
        meeting.end_time = None

        await meeting.compute_end_time()

        expected_end = test_start + timedelta(hours=1)

        # end_time may be a datetime or ISO string depending on processing
        if isinstance(meeting.end_time, str):
            from dateutil.parser import isoparse

            end_dt = isoparse(meeting.end_time)
        else:
            end_dt = meeting.end_time

        self.assertEqual(end_dt.hour, expected_end.hour)
        self.assertEqual(end_dt.minute, expected_end.minute)
        self.assertEqual(end_dt.year, expected_end.year)
        self.assertEqual(end_dt.month, expected_end.month)
        self.assertEqual(end_dt.day, expected_end.day)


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
        await meeting.update(attendees=[["L", contact.id]])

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
            attendees=[["L", contact1.id], ["L", contact2.id], ["L", contact3.id]],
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
    """Video-link generation."""

    async def test_generate_video_link(self):
        Meeting = get_model("Meeting")
        meeting = await Meeting.create(name="Sprint Review!")
        link = await meeting.action_generate_video_link()
        self.assertTrue(link.startswith("https://meet.jit.si/fullfinity-"))
        self.assertIn("sprint-review", link)  # slugified title
        refreshed = await Meeting.filter(id=meeting.id).first()
        self.assertEqual(refreshed.meeting_link, link)


class TestMeetingRsvp(TestCase):
    """Per-attendee RSVP status + response counts."""

    async def test_set_status_and_counts(self):
        Meeting = get_model("Meeting")
        Contact = get_model("Contact")

        a = await Contact.create(name="RSVP Alice")
        b = await Contact.create(name="RSVP Bob")
        meeting = await Meeting.create(name="RSVP Meeting")
        await meeting.update(attendees=[["L", a.id], ["L", b.id]])

        await meeting.set_attendee_status(a, "Accepted")
        await meeting.set_attendee_status(b, "Declined")

        meeting = await Meeting.filter(id=meeting.id).first()
        await meeting.compute_response_counts()
        self.assertEqual(meeting.accepted_count, 1)
        self.assertEqual(meeting.declined_count, 1)

    async def test_invalid_status_rejected(self):
        Meeting = get_model("Meeting")
        Contact = get_model("Contact")
        c = await Contact.create(name="RSVP Carol")
        meeting = await Meeting.create(name="RSVP Reject Meeting")
        await meeting.update(attendees=[["L", c.id]])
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
