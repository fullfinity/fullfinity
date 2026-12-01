# SPDX-License-Identifier: Apache-2.0
"""Core event-registration behavior: the seat guard, lifecycle and check-in."""

from datetime import datetime, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.utils import utc_now


class TestEvents(TestCase):
    async def _event(self, seats_max=0):
        Event = get_model("Event")
        begin = utc_now() + timedelta(days=7)
        return (await Event.create([{
            "name": "Test Conf", "state": "Published", "mode": "On-site",
            "date_begin": begin, "date_end": begin + timedelta(hours=6),
            "seats_limited": bool(seats_max), "seats_max": seats_max,
        }]))[0]

    async def _contact(self, name):
        return await get_model("Contact").create(name=name)

    async def _register(self, event, contact, state="Confirmed"):
        return (await get_model("Registration").create([{
            "event": event.id, "attendee": contact.id, "state": state, "source": "Backend",
        }]))[0]

    async def test_seat_guard_blocks_oversell(self):
        event = await self._event(seats_max=2)
        await self._register(event, await self._contact("A"))
        await self._register(event, await self._contact("B"))
        with self.assertRaises(UserError):
            await self._register(event, await self._contact("C"))

    async def test_cancel_releases_a_seat(self):
        event = await self._event(seats_max=1)
        reg = await self._register(event, await self._contact("A"))
        # Sold out...
        with self.assertRaises(UserError):
            await self._register(event, await self._contact("B"))
        # ...until the first cancels, freeing the seat.
        await reg.action_cancel()
        reg2 = await self._register(event, await self._contact("B"))
        self.assertEqual(reg2.state, "Confirmed")

    async def test_draft_holds_a_seat(self):
        event = await self._event(seats_max=1)
        await self._register(event, await self._contact("A"), state="Draft")
        # A Draft registration still occupies the seat.
        with self.assertRaises(UserError):
            await self._register(event, await self._contact("B"))

    async def test_check_in_marks_attended(self):
        event = await self._event()
        reg = await self._register(event, await self._contact("A"))
        await reg.action_check_in()
        self.assertEqual(reg.state, "Attended")
        self.assertTrue(reg.checked_in)
        self.assertIsNotNone(reg.checked_in_on)

    async def test_cancelled_cannot_check_in(self):
        event = await self._event()
        reg = await self._register(event, await self._contact("A"))
        await reg.action_cancel()
        with self.assertRaises(UserError):
            await reg.action_check_in()

    async def test_registration_snapshots_contact_and_token(self):
        event = await self._event()
        contact = await get_model("Contact").create(name="Dana Lee", email="dana@example.com")
        reg = await self._register(event, contact)
        self.assertEqual(reg.attendee_name, "Dana Lee")
        self.assertEqual(reg.attendee_email, "dana@example.com")
        self.assertTrue(reg.public_token)

    async def test_unlimited_event_never_sells_out(self):
        event = await self._event(seats_max=0)   # not seats_limited
        for i in range(5):
            await self._register(event, await self._contact(f"U{i}"))
        self.assertEqual(await get_model("Registration").filter(event=event.id).count(), 5)


class TestEventBadges(TestCase):
    """The badge story end to end: a shipped template, a setting that resolves to it
    without anyone opening Settings, and the data the printed badge renders from."""

    async def _event(self):
        Event = get_model("Event")
        begin = utc_now() + timedelta(days=3)
        return (await Event.create([{
            "name": "Badge Conf", "state": "Published", "mode": "On-site",
            "location": "Hall 2",
            "date_begin": begin, "date_end": begin + timedelta(hours=4),
        }]))[0]

    async def _register(self, event, name="Sam Rivers", state="Confirmed", ticket=None, org=None):
        contact = await get_model("Contact").create(name=name, parent=org.id if org else None)
        return (await get_model("Registration").create([{
            "event": event.id, "attendee": contact.id, "state": state,
            "source": "Backend", "ticket": ticket.id if ticket else None,
        }]))[0]

    async def test_blank_setting_resolves_to_the_shipped_badge(self):
        """Nothing stored is the normal state of an override — it must still print."""
        shipped = await get_model("ReportAction").filter(identifier="event_badge_report").first()
        self.assertIsNotNone(shipped, "the events module must ship a badge report")
        resolved = await get_model("Configuration").get_config("events_badge_report")
        self.assertEqual(resolved, shipped.id)

    async def test_print_badge_targets_the_configured_report(self):
        event = await self._event()
        reg = await self._register(event)
        result = await reg.action_print_badge()
        shipped = await get_model("ReportAction").filter(identifier="event_badge_report").first()
        self.assertEqual(result["type"], "report")
        self.assertEqual(result["report_id"], shipped.id)
        self.assertEqual(result["model"], "Registration")
        self.assertEqual(result["instance_ids"], [reg.id])

    async def test_cancelled_registration_has_no_badge(self):
        event = await self._event()
        reg = await self._register(event)
        await reg.action_cancel()
        with self.assertRaises(UserError):
            await reg.action_print_badge()

    async def test_event_prints_one_badge_per_attendee(self):
        event = await self._event()
        first = await self._register(event, "Ada Byron")
        second = await self._register(event, "Bo Chen", state="Draft")
        gone = await self._register(event, "Cy Dane")
        await gone.action_cancel()

        result = await event.action_print_badges()
        # Draft holds a seat and is settled at the desk, so it gets a badge; Cancelled
        # does not.
        self.assertEqual(sorted(result["instance_ids"]), sorted([first.id, second.id]))

    async def test_event_with_nobody_registered_says_so(self):
        event = await self._event()
        with self.assertRaises(UserError):
            await event.action_print_badges()

    async def test_badge_data_carries_what_the_template_prints(self):
        event = await self._event()
        ticket = (await get_model("EventTicket").create([{
            "event": event.id, "name": "Speaker", "is_free": True,
        }]))[0]
        org = await get_model("Contact").create(name="Northwind Ltd", entity_type="Company")
        reg = await self._register(event, "Sam Rivers", ticket=ticket, org=org)

        data = await reg.report_badge_data()
        self.assertEqual(data["event_name"], "Badge Conf")
        self.assertEqual(data["location"], "Hall 2")
        self.assertEqual(data["ticket"], "Speaker")
        self.assertEqual(data["attendee_org"], "Northwind Ltd")
        self.assertTrue(data["event_date"])
        self.assertEqual(data["reference"], f"#{reg.id}")


class TestEventBadgeRender(TestCase):
    """The shipped badge must actually render — a badge nobody can print is not a badge."""

    async def setUp(self):
        admin = await self.ensure_admin_user()
        if not admin.default_company:
            company = await get_model("Company").filter().first()
            if company:
                await admin.update(default_company=company.id)
        self.act_as(admin)

    async def _registration(self):
        Event = get_model("Event")
        begin = utc_now() + timedelta(days=3)
        event = (await Event.create([{
            "name": "Render Conf", "state": "Published", "mode": "On-site", "location": "Hall 2",
            "date_begin": begin, "date_end": begin + timedelta(hours=4),
        }]))[0]
        contact = await get_model("Contact").create(name="Sam Rivers")
        return (await get_model("Registration").create([{
            "event": event.id, "attendee": contact.id, "state": "Confirmed", "source": "Backend",
        }]))[0]

    async def test_rendered_badge_carries_the_scannable_code(self):
        from fullfinity.engine.reports import generate_pdf_bytes

        reg = await self._registration()
        report = await get_model("ReportAction").filter(identifier="event_badge_report").first()
        await report.update(report_type="HTML")  # rolled back after the test
        content, _filename, media_type = await generate_pdf_bytes(
            report_id=report.id, model="Registration", instance_ids=[reg.id],
        )
        self.assertEqual(media_type, "text/html; charset=utf-8")
        html = content.decode()
        self.assertIn("Sam Rivers", html)
        self.assertIn("Render Conf", html)
        self.assertIn(reg.public_token, html)
        self.assertIn("data:image/png;base64,", html)  # the QR of that token
        # A badge owns its whole page — none of the company letterhead chrome.
        for marker in ("report-header", "header-company-name", "page-footer-left"):
            self.assertNotIn(marker, html, f"badge carries letterhead chrome: {marker}")

    async def test_badge_pdf_renders(self):
        from fullfinity.engine.reports import generate_pdf_bytes

        reg = await self._registration()
        report = await get_model("ReportAction").filter(identifier="event_badge_report").first()
        content, filename, media_type = await generate_pdf_bytes(
            report_id=report.id, model="Registration", instance_ids=[reg.id],
        )
        self.assertEqual(media_type, "application/pdf")
        self.assertEqual(content[:5], b"%PDF-")
        self.assertEqual(filename, "Badge Sam Rivers.pdf")

    async def test_web_badge_page_shows_the_same_code(self):
        """The badge an attendee opens on their phone must carry the scannable code —
        that page IS the badge for anyone who never prints one."""
        from fullfinity.modules.events.routes.events import EventController, _env

        reg = await self._registration()
        badge = await EventController()._badge_view(reg)
        self.assertEqual(badge["token"], reg.public_token)
        self.assertTrue(badge["qr"].startswith("data:image/png;base64,"))

        html = _env.get_template("event_badge.jinja").render(badge=badge)
        self.assertIn(badge["qr"], html)
        self.assertIn("Sam Rivers", html)


class TestPublicSpeakerLinks(TestCase):
    """The speaker form collects a website, X and LinkedIn "for the event page" — the
    page has to show them. It used to drop them: only name, title, photo and bio reached it."""

    async def test_the_event_page_shows_a_speakers_links(self):
        from fullfinity.modules.events.routes.events import EventController, _env

        begin = utc_now() + timedelta(days=7)
        event = (await get_model("Event").create([{
            "name": "Links Conf", "state": "Published", "mode": "On-site",
            "date_begin": begin, "date_end": begin + timedelta(hours=6),
        }]))[0]
        speaker = (await get_model("EventSpeaker").create([{
            "event": event.id, "name": "Ada Speaker",
            "website": "https://ada.example", "twitter": "@ada_speaks",
            "linkedin": "https://linkedin.com/in/ada",
        }]))[0]
        row = EventController._speaker_row(speaker)
        self.assertEqual(
            [link["url"] for link in row["links"]],
            ["https://ada.example", "https://x.com/ada_speaks", "https://linkedin.com/in/ada"],
        )
        html = _env.get_template("event_detail.jinja").render(
            event={"name": event.name}, agenda=[], speakers=[row], register_config={},
        )
        for url in ("https://ada.example", "https://x.com/ada_speaks", "https://linkedin.com/in/ada"):
            self.assertIn(f'href="{url}"', html)

    async def test_a_speaker_without_links_shows_none(self):
        from fullfinity.modules.events.routes.events import EventController

        begin = utc_now() + timedelta(days=7)
        event = (await get_model("Event").create([{
            "name": "Plain Conf", "state": "Published", "mode": "On-site",
            "date_begin": begin, "date_end": begin + timedelta(hours=6),
        }]))[0]
        speaker = (await get_model("EventSpeaker").create([{"event": event.id, "name": "No Links"}]))[0]
        self.assertEqual(EventController._speaker_row(speaker)["links"], [])


class TestSendJoinLink(TestCase):
    """Send Join Link says what it did — and refuses, rather than "sending" nothing in
    silence, when the registration has no email address."""

    async def _registration(self, email):
        begin = utc_now() + timedelta(days=7)
        event = (await get_model("Event").create([{
            "name": "Join Webinar", "state": "Published", "mode": "Online",
            "online_join_url": "https://live.example/join",
            "date_begin": begin, "date_end": begin + timedelta(hours=1),
        }]))[0]
        contact = (await get_model("Contact").create(name="Joiner"))[0]
        return (await get_model("Registration").create([{
            "event": event.id, "attendee": contact.id, "state": "Confirmed",
            "attendee_name": "Joiner", "attendee_email": email,
        }]))[0]

    async def test_a_registration_without_email_is_refused(self):
        reg = await self._registration(None)
        with self.assertRaises(UserError):
            await reg.action_send_join_url()

    async def test_sending_reports_how_many(self):
        from unittest.mock import AsyncMock, patch

        reg = await self._registration("joiner@example.com")
        with patch.object(get_model("OutgoingMailServer"), "send_email", new=AsyncMock()) as sent:
            result = await reg.action_send_join_url()
        self.assertEqual(sent.await_count, 1)
        self.assertEqual(result["type"], "notify")
        self.assertIn("1", result["message"])
