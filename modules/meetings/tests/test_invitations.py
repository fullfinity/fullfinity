# SPDX-License-Identifier: Apache-2.0
"""Meeting invitations and RSVP.

Pins:
- an invitation (with a calendar file) goes to each attendee when a meeting is created,
  never to its organizer, and not for a meeting that is already over;
- only news is emailed: a re-save or a new title sends nothing, an added attendee is the
  only one invited, a move updates everyone (same UID, higher SEQUENCE) and asks them again;
- a removed attendee and a deleted meeting send cancellations;
- "Email Invitations" off sends nothing; Send Invitations is the explicit door, and is
  harmless to press twice;
- the attendee's link records their answer (and a series answer covers the series), and
  the answer page never records anything on a GET.

Run with:
    ./fullfinity-server -c config.yaml test --module meetings -k test_invitations
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


def _future(days=3, hour=10):
    day = datetime.now(timezone.utc) + timedelta(days=days)
    return day.replace(hour=hour, minute=0, second=0, microsecond=0, tzinfo=None)


class _InviteCase(TestCase):

    async def setUp(self):
        Contact = get_model("Contact")
        self.ann = (await Contact.create(name="Invite Ann", email="ann@invite.example"))[0]
        self.bob = (await Contact.create(name="Invite Bob", email="bob@invite.example"))[0]
        self.cat = (await Contact.create(name="Invite Cat", email="cat@invite.example"))[0]
        self.noemail = (await Contact.create(name="Invite NoMail"))[0]
        self.queue = AsyncMock()
        self._patch = patch.object(get_model("Message"), "queue_email", new=self.queue)
        self._patch.start()

    async def tearDown(self):
        self._patch.stop()

    def sent(self):
        """[(to, subject, ics text)] for every email queued since the last call."""
        out = []
        for call in self.queue.await_args_list:
            kwargs = call.kwargs
            ics = ""
            for attachment in kwargs.get("attachments") or []:
                ics = attachment.name
            out.append((kwargs["contact_emails"][0], kwargs["subject"], ics, kwargs.get("attachments")))
        self.queue.reset_mock()
        return out

    async def _meeting(self, attendees, **vals):
        start = vals.pop("start_time", _future())
        return (await get_model("Meeting").create(
            name=vals.pop("name", "Planning Session"),
            start_time=start,
            end_time=start + timedelta(hours=1),
            attendees=[["link", c.id] for c in attendees],
            **vals,
        ))[0]

    async def _row(self, meeting, contact):
        return await get_model("FkMeetingAttendee").filter(meeting=meeting.id, contact=contact.id).first()


class TestInvitationsGoOut(_InviteCase):

    async def test_a_video_call_invitation_carries_its_link(self):
        """The link is created before the invitations go out, so the first email has it."""
        meeting = await self._meeting([self.ann], video_call=True)
        stored = await get_model("Meeting").filter(id=meeting.id).bypass_cache().first()
        self.assertTrue(stored.meeting_link)
        bodies = [call.kwargs["body"] for call in self.queue.await_args_list]
        self.assertEqual(len(bodies), 1)
        self.assertIn(stored.meeting_link, bodies[0])

    async def test_switching_a_video_call_on_tells_the_attendees(self):
        meeting = await self._meeting([self.ann])
        self.sent()
        await meeting.update(video_call=True)
        stored = await get_model("Meeting").filter(id=meeting.id).bypass_cache().first()
        bodies = [call.kwargs["body"] for call in self.queue.await_args_list]
        self.assertEqual(len(bodies), 1)
        self.assertIn(stored.meeting_link, bodies[0])

    async def test_creating_a_meeting_invites_each_attendee_with_a_calendar_file(self):
        meeting = await self._meeting([self.ann, self.bob])
        sent = self.sent()
        self.assertEqual(sorted(to for to, *_ in sent), ["ann@invite.example", "bob@invite.example"])
        for _to, subject, name, _att in sent:
            self.assertIn("Planning Session", subject)
            self.assertEqual(name, "invite.ics")
        row = await self._row(meeting, self.ann)
        self.assertEqual(row.invited_sequence, 0)
        self.assertTrue(row.rsvp_token)

    async def test_the_calendar_file_is_an_invitation_with_a_stable_identity(self):
        meeting = await self._meeting([self.ann])
        meeting = await get_model("Meeting").filter(id=meeting.id).first()
        rows = await meeting._invitation_rows()
        ics = await meeting._build_ics("REQUEST", rows)
        self.assertIn("METHOD:REQUEST", ics)
        self.assertIn(f"UID:{meeting.ical_uid}", ics)
        self.assertIn("SEQUENCE:0", ics)
        self.assertIn("mailto:ann@invite.example", ics)
        self.assertIn("PARTSTAT=NEEDS-ACTION", ics)
        await meeting.update(start_time=meeting.start_time + timedelta(days=1))
        meeting = await get_model("Meeting").filter(id=meeting.id).first()
        moved = await meeting._build_ics("REQUEST", rows)
        self.assertIn(f"UID:{meeting.ical_uid}", moved, "an update must name the same event")
        self.assertIn("SEQUENCE:1", moved, "an update must outrank the invitation it replaces")

    async def test_the_organizer_is_never_invited_to_their_own_meeting(self):
        user = (await get_model("User").create(name="Invite Organizer", email="org@invite.example"))[0]
        await user.fetch_related("contact")
        self.assertIsNotNone(user.contact)
        await self._meeting([user.contact, self.ann], organizer=user.id)
        self.assertEqual([to for to, *_ in self.sent()], ["ann@invite.example"])

    async def test_a_meeting_that_is_over_invites_nobody(self):
        past = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=3)
        await self._meeting([self.ann], start_time=past)
        self.assertEqual(self.sent(), [])


class TestOnlyNewsIsEmailed(_InviteCase):

    async def test_a_resave_or_a_new_title_sends_nothing(self):
        meeting = await self._meeting([self.ann])
        self.sent()
        await meeting.update(start_time=meeting.start_time, location=None)
        await meeting.update(name="Planning Session (renamed)", description="<p>Agenda</p>")
        self.assertEqual(self.sent(), [])

    async def test_an_added_attendee_is_the_only_one_invited(self):
        meeting = await self._meeting([self.ann])
        self.sent()
        await meeting.update(attendees=[["link", self.bob.id]])
        self.assertEqual([to for to, *_ in self.sent()], ["bob@invite.example"])

    async def test_a_move_updates_everyone_and_asks_again(self):
        meeting = await self._meeting([self.ann, self.bob])
        self.sent()
        await meeting.respond_to_invitation((await self._row(meeting, self.ann)).rsvp_token, "Accepted")
        await meeting.update(start_time=meeting.start_time + timedelta(hours=2))
        sent = self.sent()
        self.assertEqual(sorted(to for to, *_ in sent), ["ann@invite.example", "bob@invite.example"])
        self.assertTrue(all("Planning Session" in subject for _to, subject, *_ in sent))
        refreshed = await get_model("Meeting").filter(id=meeting.id).first()
        self.assertEqual(refreshed.invitation_sequence, 1)
        self.assertEqual((await self._row(meeting, self.ann)).status, "Needs Action",
                         "an answer given for the old time does not hold for the new one")
        self.assertEqual((await self._row(meeting, self.ann)).invited_sequence, 1)

    async def test_a_new_place_is_an_update_that_keeps_answers(self):
        meeting = await self._meeting([self.ann])
        self.sent()
        await meeting.respond_to_invitation((await self._row(meeting, self.ann)).rsvp_token, "Accepted")
        await meeting.update(location="Room 4")
        self.assertEqual([to for to, *_ in self.sent()], ["ann@invite.example"])
        self.assertEqual((await self._row(meeting, self.ann)).status, "Accepted")

    async def test_a_removed_attendee_is_told_it_is_cancelled_for_them(self):
        meeting = await self._meeting([self.ann, self.bob])
        self.sent()
        await meeting.update(attendees=[["unlink", self.bob.id]])
        sent = self.sent()
        self.assertEqual([to for to, *_ in sent], ["bob@invite.example"])
        self.assertEqual(sent[0][2], "cancel.ics")

    async def test_deleting_the_meeting_cancels_it_for_everyone_who_has_not_declined(self):
        meeting = await self._meeting([self.ann, self.bob])
        self.sent()
        await meeting.respond_to_invitation((await self._row(meeting, self.bob)).rsvp_token, "Declined")
        rows = await meeting._invitation_rows()
        ics = await meeting._build_ics("CANCEL", rows)
        self.assertIn("METHOD:CANCEL", ics)
        self.assertIn("STATUS:CANCELLED", ics)
        await meeting.delete()
        sent = self.sent()
        self.assertEqual([to for to, *_ in sent], ["ann@invite.example"])
        self.assertEqual(sent[0][2], "cancel.ics")


class TestExplicitControl(_InviteCase):

    async def test_switched_off_sends_nothing_and_the_button_sends_once(self):
        meeting = await self._meeting([self.ann, self.noemail], send_invitations=False)
        await meeting.update(start_time=meeting.start_time + timedelta(hours=1))
        self.assertEqual(self.sent(), [])

        result = await meeting.action_send_invitations()
        self.assertEqual([to for to, *_ in self.sent()], ["ann@invite.example"])
        self.assertEqual(result["type"], "notify")
        self.assertEqual(result["color"], "orange", "an attendee without an address is reported")

        again = await meeting.action_send_invitations()
        self.assertEqual(self.sent(), [], "pressing it twice must not email anyone twice")
        self.assertIn("already has the latest invitation", again["message"])

    async def test_turning_it_on_invites_the_attendees(self):
        meeting = await self._meeting([self.ann], send_invitations=False)
        self.assertEqual(self.sent(), [])
        await meeting.update(send_invitations=True)
        self.assertEqual([to for to, *_ in self.sent()], ["ann@invite.example"])

    async def test_send_invitations_needs_attendees(self):
        meeting = await self._meeting([])
        with self.assertRaises(UserError):
            await meeting.action_send_invitations()

    async def test_a_calendar_sync_never_sends_invitations(self):
        start = _future()
        await get_model("Meeting").create(
            ctx={"from_google": True}, name="Synced", start_time=start,
            end_time=start + timedelta(hours=1), attendees=[["link", self.ann.id]],
        )
        self.assertEqual(self.sent(), [])


class TestSeries(_InviteCase):

    async def test_generating_a_series_sends_one_invitation_with_its_rule(self):
        meeting = await self._meeting(
            [self.ann], recurrence="Weekly", recurrence_interval=1, recurrence_count=3,
        )
        sent = self.sent()
        self.assertEqual(len(sent), 1)
        meeting = await get_model("Meeting").filter(id=meeting.id).first()
        ics = await meeting._build_ics("REQUEST", await meeting._invitation_rows())
        self.assertIn("RRULE:FREQ=WEEKLY;INTERVAL=1;COUNT=3", ics)

        await meeting.action_generate_recurrences()
        self.assertEqual(self.sent(), [], "the series invitation already covers each occurrence")
        await meeting.action_generate_recurrences()
        self.assertEqual(self.sent(), [], "regenerating is not a cancellation")

        occurrence = await get_model("Meeting").filter(recurrence_parent=meeting.id).order_by("start_time ASC").first()
        await occurrence.update(start_time=occurrence.start_time + timedelta(hours=3))
        sent = self.sent()
        self.assertEqual([to for to, *_ in sent], ["ann@invite.example"])
        occurrence = await get_model("Meeting").filter(id=occurrence.id).first()
        moved = await occurrence._build_ics("REQUEST", await occurrence._invitation_rows())
        self.assertIn(f"UID:{meeting.ical_uid}", moved, "an occurrence is addressed through its series")
        self.assertIn("RECURRENCE-ID:", moved)
        self.assertNotIn("RRULE", moved)

    async def test_answering_the_series_answers_the_occurrences_ahead(self):
        meeting = await self._meeting(
            [self.ann], recurrence="Weekly", recurrence_interval=1, recurrence_count=3,
        )
        await meeting.action_generate_recurrences()
        token = (await self._row(meeting, self.ann)).rsvp_token
        await get_model("Meeting").respond_to_invitation(token, "Declined")
        occurrences = await get_model("Meeting").filter(recurrence_parent=meeting.id).all()
        self.assertEqual(len(occurrences), 2)
        for occurrence in occurrences:
            self.assertEqual((await self._row(occurrence, self.ann)).status, "Declined")


class TestRsvp(_InviteCase):

    async def test_the_link_records_the_answer_and_the_meeting_shows_it(self):
        meeting = await self._meeting([self.ann, self.bob, self.cat])
        Meeting = get_model("Meeting")
        await Meeting.respond_to_invitation((await self._row(meeting, self.ann)).rsvp_token, "Accepted")
        await Meeting.respond_to_invitation((await self._row(meeting, self.bob)).rsvp_token, "Tentative")
        await Meeting.respond_to_invitation((await self._row(meeting, self.cat)).rsvp_token, "Declined")
        meeting = await Meeting.filter(id=meeting.id).first()
        self.assertEqual((meeting.accepted_count, meeting.tentative_count, meeting.declined_count), (1, 1, 1))
        by_name = {row["name"]: row["status"] for row in meeting.attendee_responses}
        self.assertEqual(by_name, {"Invite Ann": "Accepted", "Invite Bob": "Tentative", "Invite Cat": "Declined"})
        row = await self._row(meeting, self.ann)
        self.assertIsNotNone(row.responded_at)

    async def test_an_unknown_token_or_answer_records_nothing(self):
        meeting = await self._meeting([self.ann])
        Meeting = get_model("Meeting")
        self.assertIsNone(await Meeting.respond_to_invitation("not-a-token", "Accepted"))
        with self.assertRaises(UserError):
            await Meeting.respond_to_invitation((await self._row(meeting, self.ann)).rsvp_token, "Needs Action")
        self.assertEqual((await self._row(meeting, self.ann)).status, "Needs Action")

    async def test_the_answer_page_offers_the_answers_and_a_get_never_records_one(self):
        import inspect

        from fullfinity.modules.meetings.routes.rsvp import MeetingRsvpController, _env

        # The GET handler must not answer: mail scanners open every link in an email.
        self.assertNotIn("respond_to_invitation", inspect.getsource(MeetingRsvpController.meeting_rsvp))
        html = _env.get_template("meeting_rsvp.jinja").render(
            rsvp={"name": "Planning Session", "when": "Monday", "location": "Room 4",
                  "meeting_link": "", "organizer": "Org", "attendee": "Ann", "status": "Needs Action"},
            action_url="/meeting/rsvp/tok", just_answered=False, preselect="Accepted",
        )
        self.assertIn('method="post"', html)
        for answer in ("Accepted", "Tentative", "Declined"):
            self.assertIn(f'value="{answer}"', html)
        self.assertIn('value="Accepted" class="chosen"', html)
        missing = _env.get_template("meeting_rsvp.jinja").render(
            rsvp=None, action_url="/x", just_answered=False, preselect=None,
        )
        self.assertNotIn("<form", missing)

    async def test_the_invitation_email_renders_in_the_template(self):
        meeting = await self._meeting([])
        await meeting.update(attendees=[["link", self.ann.id]])
        self.queue.reset_mock()
        row = await get_model("FkMeetingAttendee").filter(
            meeting=meeting.id, contact=self.ann.id,
        ).prefetch_related("contact").first()
        await meeting._email_attendee(row, "invite")
        kwargs = self.queue.await_args.kwargs
        self.assertIn("Planning Session", kwargs["subject"])
        self.assertIn(f"/meeting/rsvp/{row.rsvp_token}?answer=Accepted", kwargs["body"])
        self.assertIn("Invite Ann", kwargs["body"])


# ----------------------------------------------------------------- answers from a calendar
#
# Real iTIP REPLY mail, as Gmail and Outlook send it when an attendee presses Yes / Maybe /
# No inside their own calendar. The calendar part is what matters; the rest is the shape the
# two clients wrap it in (Gmail: a text/calendar alternative AND an invite.ics attachment;
# Outlook: a base64 text/calendar alternative with a Windows time zone, marked
# X-Auto-Response-Suppress).

import base64 as _b64
import email as _email
from zoneinfo import ZoneInfo as _Zone


def _stamp(dt):
    return dt.strftime("%Y%m%dT%H%M%SZ")


def _google_reply(*, uid, sender, attendee, partstat, sequence=0, organizer="meetings@acme.example",
                  start=None, extra_headers=""):
    start = start or _future()
    end = start + timedelta(hours=1)
    ics = (
        "BEGIN:VCALENDAR\r\n"
        "PRODID:-//Google Inc//Google Calendar 70.9054//EN\r\n"
        "VERSION:2.0\r\n"
        "CALSCALE:GREGORIAN\r\n"
        "METHOD:REPLY\r\n"
        "BEGIN:VEVENT\r\n"
        f"DTSTART:{_stamp(start)}\r\n"
        f"DTEND:{_stamp(end)}\r\n"
        "DTSTAMP:20261123T101500Z\r\n"
        f"ORGANIZER;CN=Org Person:mailto:{organizer}\r\n"
        f"UID:{uid}\r\n"
        f"ATTENDEE;CUTYPE=INDIVIDUAL;ROLE=REQ-PARTICIPANT;PARTSTAT={partstat};CN=Invite Ann;X-NUM-GUESTS=0:mailto:{attendee}\r\n"
        "CREATED:20261120T090000Z\r\n"
        "DESCRIPTION:\r\n"
        "LAST-MODIFIED:20261123T101500Z\r\n"
        "LOCATION:\r\n"
        f"SEQUENCE:{sequence}\r\n"
        "STATUS:CONFIRMED\r\n"
        "SUMMARY:Planning Session\r\n"
        "TRANSP:OPAQUE\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    raw = (
        f"From: Invite Ann <{sender}>\r\n"
        f"To: {organizer}\r\n"
        "Subject: Accepted: Planning Session @ Mon Dec 1, 2026 10am - 11am (UTC) (Invite Ann)\r\n"
        "Message-ID: <000000000000g00gle@google.com>\r\n"
        f"{extra_headers}"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/mixed; boundary="000000000000a1"\r\n'
        "\r\n"
        "--000000000000a1\r\n"
        'Content-Type: multipart/alternative; boundary="000000000000a0"\r\n'
        "\r\n"
        "--000000000000a0\r\n"
        'Content-Type: text/plain; charset="UTF-8"; format=flowed; delsp=yes\r\n'
        "\r\n"
        "Invite Ann has accepted this invitation.\r\n"
        "--000000000000a0\r\n"
        'Content-Type: text/calendar; charset="UTF-8"; method=REPLY\r\n'
        "Content-Transfer-Encoding: 7bit\r\n"
        "\r\n"
        f"{ics}"
        "--000000000000a0--\r\n"
        "--000000000000a1\r\n"
        'Content-Type: application/ics; name="invite.ics"\r\n'
        'Content-Disposition: attachment; filename="invite.ics"\r\n'
        "Content-Transfer-Encoding: base64\r\n"
        "\r\n"
        f"{_b64.encodebytes(ics.encode()).decode()}"
        "--000000000000a1--\r\n"
    )
    return _email.message_from_bytes(raw.encode())


def _outlook_reply(*, uid, sender, attendee, partstat, sequence=0, start=None, recurrence_id=None):
    """`start`/`recurrence_id` are naive UTC; written the way Outlook writes them, in the
    sender's own Windows-named zone with its VTIMEZONE."""
    pacific = _Zone("America/Los_Angeles")

    def local(dt):
        return dt.replace(tzinfo=timezone.utc).astimezone(pacific).strftime("%Y%m%dT%H%M%S")

    start = start or _future()
    end = start + timedelta(hours=1)
    rid = (
        f"RECURRENCE-ID;TZID=Pacific Standard Time:{local(recurrence_id)}\r\n" if recurrence_id else ""
    )
    attendee_line = f"ATTENDEE;PARTSTAT={partstat};CN=Invite Bob:mailto:{attendee}"
    # Folded at 75 octets, as Exchange folds it.
    folded = attendee_line[:75] + "\r\n " + attendee_line[75:] if len(attendee_line) > 75 else attendee_line
    ics = (
        "BEGIN:VCALENDAR\r\n"
        "METHOD:REPLY\r\n"
        "PRODID:Microsoft Exchange Server 2010\r\n"
        "VERSION:2.0\r\n"
        "BEGIN:VTIMEZONE\r\n"
        "TZID:Pacific Standard Time\r\n"
        "BEGIN:STANDARD\r\n"
        "DTSTART:16010101T020000\r\n"
        "TZOFFSETFROM:-0700\r\n"
        "TZOFFSETTO:-0800\r\n"
        "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=1SU;BYMONTH=11\r\n"
        "END:STANDARD\r\n"
        "BEGIN:DAYLIGHT\r\n"
        "DTSTART:16010101T020000\r\n"
        "TZOFFSETFROM:-0800\r\n"
        "TZOFFSETTO:-0700\r\n"
        "RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=2SU;BYMONTH=3\r\n"
        "END:DAYLIGHT\r\n"
        "END:VTIMEZONE\r\n"
        "BEGIN:VEVENT\r\n"
        f"{folded}\r\n"
        "COMMENT;LANGUAGE=en-US:\\n\r\n"
        "SUMMARY;LANGUAGE=en-US:Tentative: Planning Session\r\n"
        f"DTSTART;TZID=Pacific Standard Time:{local(start)}\r\n"
        f"DTEND;TZID=Pacific Standard Time:{local(end)}\r\n"
        f"UID:{uid}\r\n"
        f"{rid}"
        "CLASS:PUBLIC\r\n"
        "PRIORITY:5\r\n"
        "DTSTAMP:20261123T101500Z\r\n"
        "TRANSP:OPAQUE\r\n"
        "STATUS:CONFIRMED\r\n"
        f"SEQUENCE:{sequence}\r\n"
        "LOCATION;LANGUAGE=en-US:\r\n"
        f"X-MICROSOFT-CDO-APPT-SEQUENCE:{sequence}\r\n"
        "X-MICROSOFT-CDO-REPLYTIME:20261123T101500Z\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    raw = (
        f"From: Invite Bob <{sender}>\r\n"
        "To: meetings@acme.example\r\n"
        "Subject: Tentative: Planning Session\r\n"
        "Thread-Topic: Planning Session\r\n"
        "Message-ID: <BY5PR00MB0000@namprd00.prod.outlook.com>\r\n"
        "X-MS-Has-Attach:\r\n"
        "X-Auto-Response-Suppress: All\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/alternative; boundary="_000_BY5PR_"\r\n'
        "\r\n"
        "--_000_BY5PR_\r\n"
        'Content-Type: text/plain; charset="us-ascii"\r\n'
        "\r\n"
        "\r\n"
        "--_000_BY5PR_\r\n"
        'Content-Type: text/calendar; charset="utf-8"; method=REPLY\r\n'
        "Content-Transfer-Encoding: base64\r\n"
        "\r\n"
        f"{_b64.encodebytes(ics.encode()).decode()}"
        "--_000_BY5PR_--\r\n"
    )
    return _email.message_from_bytes(raw.encode())


class TestAnswersFromTheAttendeesCalendar(_InviteCase):
    """An attendee who answers inside Gmail or Outlook sends an iTIP REPLY to the
    invitation's ORGANIZER. It used to reach nobody who recorded it."""

    async def _inbox(self):
        return await get_model("IncomingMailServer").new({"name": "Meetings inbox", "server": "imap.acme.example"})

    async def _take_in(self, msg):
        return await (await self._inbox())._process_inbound_email(msg)

    async def test_the_invitation_names_the_mailbox_we_read_as_organizer(self):
        Incoming = get_model("IncomingMailServer")
        await Incoming.filter().delete()
        organizer = await get_model("User").filter(email__isnull=False).order_by("id ASC").first()
        meeting = await self._meeting([self.ann, self.bob], organizer=organizer.id)
        rows = await meeting._invitation_rows()
        await meeting.fetch_related("organizer")
        ics = (await meeting._build_ics("REQUEST", rows)).replace("\r\n ", "")   # unfolded
        self.assertIn(f":mailto:{meeting.organizer.email}", ics, "no incoming server: the organizer's own")
        for contact in (self.ann, self.bob):
            line = next(line for line in ics.split("\r\n") if contact.email in line)
            self.assertIn("RSVP=TRUE", line)

        await Incoming.create(
            name="Meetings inbox", server="imap.acme.example", username="meetings@acme.example",
        )
        ics = (await meeting._build_ics("REQUEST", rows)).replace("\r\n ", "")
        organizer = next(line for line in ics.split("\r\n") if line.startswith("ORGANIZER"))
        self.assertTrue(organizer.endswith(":mailto:meetings@acme.example"), organizer)
        self.assertIn(meeting.organizer.name, organizer, "still named after the person")

    async def test_a_gmail_yes_is_recorded(self):
        meeting = await self._meeting([self.ann, self.bob])
        msg = _google_reply(uid=meeting.ical_uid, sender="ann@invite.example",
                            attendee="ann@invite.example", partstat="ACCEPTED")
        self.assertTrue(await self._take_in(msg))
        self.assertEqual((await self._row(meeting, self.ann)).status, "Accepted")
        self.assertEqual((await self._row(meeting, self.bob)).status, "Needs Action")
        notes = await get_model("Message").filter(model="Meeting", document=meeting.id, message_type="Note").all()
        self.assertEqual(sum("accepted the invitation" in (n.content or "") for n in notes), 1,
                         "Gmail's two copies of the answer are one answer")

    async def test_an_outlook_maybe_is_recorded(self):
        meeting = await self._meeting([self.ann, self.bob])
        msg = _outlook_reply(uid=meeting.ical_uid, sender="bob@invite.example",
                             attendee="bob@invite.example", partstat="TENTATIVE")
        self.assertTrue(await self._take_in(msg), "Exchange's X-Auto-Response-Suppress does not drop it")
        self.assertEqual((await self._row(meeting, self.bob)).status, "Tentative")

    async def test_an_outlook_no_to_one_occurrence_answers_that_occurrence_only(self):
        meeting = await self._meeting([self.bob], recurrence="Weekly", recurrence_interval=1, recurrence_count=3)
        await meeting.action_generate_recurrences()
        occurrences = await get_model("Meeting").filter(recurrence_parent=meeting.id).order_by("start_time ASC").all()
        second, third = occurrences
        msg = _outlook_reply(uid=meeting.ical_uid, sender="bob@invite.example", attendee="bob@invite.example",
                             partstat="DECLINED", start=second.start_time, recurrence_id=second.recurrence_origin_start)
        self.assertTrue(await self._take_in(msg))
        self.assertEqual((await self._row(second, self.bob)).status, "Declined")
        self.assertEqual((await self._row(meeting, self.bob)).status, "Needs Action")
        self.assertEqual((await self._row(third, self.bob)).status, "Needs Action")

        # A Yes to the whole series answers it and the occurrences ahead, as the link does.
        msg = _google_reply(uid=meeting.ical_uid, sender="bob@invite.example",
                            attendee="bob@invite.example", partstat="ACCEPTED")
        await self._take_in(msg)
        for m in (meeting, second, third):
            self.assertEqual((await self._row(m, self.bob)).status, "Accepted")

    async def test_nobody_answers_for_someone_else(self):
        meeting = await self._meeting([self.ann, self.bob])
        # Bob's mailbox sending an answer in Ann's name.
        await self._take_in(_google_reply(uid=meeting.ical_uid, sender="bob@invite.example",
                                          attendee="ann@invite.example", partstat="DECLINED"))
        self.assertEqual((await self._row(meeting, self.ann)).status, "Needs Action")
        # Someone not on the meeting answering for themselves.
        await self._take_in(_google_reply(uid=meeting.ical_uid, sender="cat@invite.example",
                                          attendee="cat@invite.example", partstat="ACCEPTED"))
        self.assertIsNone(await self._row(meeting, self.cat))
        # A forged From the receiving mailbox already caught.
        forged = _google_reply(
            uid=meeting.ical_uid, sender="ann@invite.example", attendee="ann@invite.example",
            partstat="DECLINED",
            extra_headers="Authentication-Results: mx.acme.example; spf=fail; dkim=none; dmarc=fail (p=NONE)\r\n",
        )
        await self._take_in(forged)
        self.assertEqual((await self._row(meeting, self.ann)).status, "Needs Action")

    async def test_an_unknown_event_is_ignored(self):
        meeting = await self._meeting([self.ann])
        msg = _google_reply(uid="not-ours@calendar.google.com", sender="ann@invite.example",
                            attendee="ann@invite.example", partstat="ACCEPTED")
        await self._take_in(msg)
        self.assertEqual((await self._row(meeting, self.ann)).status, "Needs Action")

    async def test_an_answer_to_the_old_time_is_stale(self):
        meeting = await self._meeting([self.ann])
        await meeting.update(start_time=meeting.start_time + timedelta(days=1),
                             end_time=meeting.end_time + timedelta(days=1))
        self.sent()
        await self._take_in(_google_reply(uid=meeting.ical_uid, sender="ann@invite.example",
                                          attendee="ann@invite.example", partstat="ACCEPTED", sequence=0))
        self.assertEqual((await self._row(meeting, self.ann)).status, "Needs Action",
                         "a Yes to the old time is not a Yes to the new one")
        await self._take_in(_google_reply(uid=meeting.ical_uid, sender="ann@invite.example",
                                          attendee="ann@invite.example", partstat="ACCEPTED", sequence=1))
        self.assertEqual((await self._row(meeting, self.ann)).status, "Accepted")


class TestReadingACalendarFile(TestCase):

    async def test_folding_quoting_and_zones(self):
        from fullfinity.modules.core.ics import parse_ics

        text = (
            "BEGIN:VCALENDAR\r\nMETHOD:REPLY\r\n"
            "BEGIN:VTIMEZONE\r\nTZID:India Standard Time\r\nBEGIN:STANDARD\r\nTZOFFSETTO:+0530\r\n"
            "END:STANDARD\r\nEND:VTIMEZONE\r\n"
            "BEGIN:VEVENT\r\nUID:abc@fullfinity\r\nSEQUENCE:2\r\n"
            'ATTENDEE;CN="Doe; Jane: PhD";PARTSTAT=declined:MAILTO:Jane.Doe@Example.COM\r\n'
            "ATTENDEE;PARTSTAT=ACCEPTED;CN=Long Name That Goes On:mailto:someone.with.a.lo\r\n"
            " ng.address@example.com\r\n"
            "RECURRENCE-ID;TZID=India Standard Time:20261201T153000\r\n"
            "END:VEVENT\r\nEND:VCALENDAR\r\n"
        )
        parsed = parse_ics(text)
        self.assertEqual(parsed["method"], "REPLY")
        (event,) = parsed["events"]
        self.assertEqual(event["uid"], "abc@fullfinity")
        self.assertEqual(event["sequence"], 2)
        self.assertEqual(event["attendees"], [
            ("jane.doe@example.com", "DECLINED"),
            ("someone.with.a.long.address@example.com", "ACCEPTED"),
        ])
        self.assertEqual(event["recurrence_ids"], [datetime(2026, 12, 1, 10, 0)])
        self.assertEqual(
            parse_ics("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nRECURRENCE-ID;TZID=Europe/Paris:20260701T120000\r\n"
                      "END:VEVENT\r\nEND:VCALENDAR\r\n")["events"][0]["recurrence_ids"],
            [datetime(2026, 7, 1, 10, 0)],
        )
