# SPDX-License-Identifier: Apache-2.0
"""What an attendee is told, and what an event's agenda switch does.

- A confirmed registration emails its attendee a confirmation (badge link, calendar file),
  once, on every path that confirms one — and never an imported one.
- Cancelling an event cancels its open registrations and emails each attendee.
- Has Agenda follows the event type, and an event without one shows no programme.

Run with:
    ./fullfinity-server -c config.yaml test --module events -k test_attendee_emails
"""

import uuid
from datetime import timedelta

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class _Fixture(TestCase):
    async def _event(self, **vals):
        begin = utc_now() + timedelta(days=7)
        values = {
            "name": f"Harbour Summit {uuid.uuid4().hex[:6]}", "state": "Published", "mode": "On-site",
            "location": "Pier 9", "date_begin": begin, "date_end": begin + timedelta(hours=6),
        }
        values.update(vals)
        return (await get_model("Event").create([values]))[0]

    async def _register(self, event, state="Confirmed", source="Website", email="ada@example.com"):
        contact = (await get_model("Contact").create(name="Ada Attendee", email=email))[0]
        return (await get_model("Registration").create([{
            "event": event.id, "attendee": contact.id, "state": state, "source": source,
            "attendee_name": "Ada Attendee", "attendee_email": email,
        }]))[0]

    async def _emails(self, reg):
        return await get_model("Message").filter(
            model="Registration", document=reg.id, delivery_channel="Email",
        ).prefetch_related("attachments").all()

    async def _setting(self, key, value):
        await set_param(key, "true" if value else "false")
        env = env_ctx.get()
        params_cache.invalidate(env.db_name if env else None)


class TestRegistrationConfirmation(_Fixture):
    async def test_a_confirmed_website_registration_is_emailed_once(self):
        event = await self._event()
        reg = await self._register(event)
        emails = await self._emails(reg)
        self.assertEqual(len(emails), 1)
        email = emails[0]
        self.assertIn("Harbour Summit", email.name)
        self.assertIn(f"/events/badge/{reg.public_token}", email.content)
        self.assertIn("Pier 9", email.content)
        self.assertEqual([a.name for a in email.attachments], ["event.ics"])
        reg = await get_model("Registration").filter(id=reg.id).first()
        self.assertIsNotNone(reg.confirmation_sent_on)
        # A later save that confirms it again sends nothing new.
        await reg.update(state="Confirmed")
        self.assertEqual(len(await self._emails(reg)), 1)

    async def test_a_draft_is_emailed_when_it_is_confirmed(self):
        event = await self._event()
        reg = await self._register(event, state="Draft")
        self.assertEqual(await self._emails(reg), [])
        await reg.action_confirm()
        self.assertEqual(len(await self._emails(reg)), 1)

    async def test_an_imported_registration_is_not_emailed(self):
        event = await self._event()
        reg = await self._register(event, source="Imported")
        self.assertEqual(await self._emails(reg), [])

    async def test_the_setting_switches_confirmations_off(self):
        await self._setting("events_send_confirmation", False)
        try:
            reg = await self._register(await self._event())
            self.assertEqual(await self._emails(reg), [])
        finally:
            await self._setting("events_send_confirmation", True)

    async def test_it_is_written_in_the_attendees_language(self):
        """A registration keeps its reader as `attendee`, not `contact` — the email must still
        come out in their language, not in whoever confirmed it."""
        from unittest.mock import AsyncMock, patch

        Language = get_model("Language")
        language = await Language.filter(code="ia").first() or (
            await Language.create(name="Interlingua", code="ia"))[0]
        event = await self._event()
        contact = (await get_model("Contact").create(
            name="Ina Lingua", email="ina@example.com", language=language.id))[0]
        loader = AsyncMock(return_value={"Starts": "Comencia"})
        with patch("fullfinity.modules.core.models.email_template.load_translations_for_language", new=loader):
            reg = (await get_model("Registration").create([{
                "event": event.id, "attendee": contact.id, "state": "Confirmed", "source": "Website",
            }]))[0]
        self.assertIn(language.id, [call.args[1] for call in loader.await_args_list])
        self.assertIn("Comencia", (await self._emails(reg))[0].content)

    async def test_an_online_event_carries_its_join_link(self):
        event = await self._event(mode="Online", location=None, online_join_url="https://live.example/room")
        reg = await self._register(event)
        self.assertIn("https://live.example/room", (await self._emails(reg))[0].content)


class TestEventCancellation(_Fixture):
    async def test_cancelling_cancels_registrations_and_tells_attendees(self):
        event = await self._event()
        confirmed = await self._register(event)
        draft = await self._register(event, state="Draft", email="bo@example.com")
        attended = await self._register(event, email="cy@example.com")
        await attended.action_check_in()

        result = await event.action_cancel()

        Registration = get_model("Registration")
        self.assertEqual((await Registration.filter(id=confirmed.id).first()).state, "Cancelled")
        self.assertEqual((await Registration.filter(id=draft.id).first()).state, "Cancelled")
        self.assertEqual((await Registration.filter(id=attended.id).first()).state, "Attended",
                         "someone who checked in was there; their registration stands")
        event = await get_model("Event").filter(id=event.id).first()
        self.assertEqual(event.state, "Cancelled")
        self.assertEqual(event.seats_reserved, 1, "the cancelled seats are released")

        cancel_mails = [m for m in await self._emails(confirmed) if "Cancelled" in m.name]
        self.assertEqual(len(cancel_mails), 1)
        self.assertEqual([a.name for a in cancel_mails[0].attachments], ["cancel.ics"])
        self.assertEqual(len([m for m in await self._emails(draft) if "Cancelled" in m.name]), 1)
        self.assertEqual([m for m in await self._emails(attended) if "Cancelled" in m.name], [])

        self.assertEqual(result["type"], "notify")
        self.assertIn("2", result["message"])

    async def test_an_event_without_registrations_says_so(self):
        result = await (await self._event()).action_cancel()
        self.assertEqual(result["type"], "notify")


class TestHasAgenda(_Fixture):
    async def test_the_type_decides_and_existing_programmes_stay(self):
        EventType = get_model("EventType")
        webinar = (await EventType.create([{"name": "Webinar", "has_agenda": False}]))[0]
        conference = (await EventType.create([{"name": "Conference", "has_agenda": True}]))[0]
        self.assertFalse((await self._event(event_type=webinar.id)).has_agenda)
        self.assertTrue((await self._event(event_type=conference.id)).has_agenda)
        self.assertTrue((await self._event()).has_agenda, "an event without a type has an agenda")

        # Switching an event with a programme to an agenda-less type keeps it shown.
        event = await self._event(event_type=conference.id)
        await get_model("EventTrack").create([{"event": event.id, "name": "Opening Keynote"}])
        await event.update(event_type=webinar.id)
        event = await get_model("Event").filter(id=event.id).first()
        self.assertTrue(event.has_agenda)

    async def test_the_event_page_leaves_the_programme_out(self):
        from unittest.mock import AsyncMock, patch

        from fullfinity.modules.events.routes.events import EventController

        event = await self._event(has_agenda=False, slug="no-agenda-summit")
        await get_model("EventSpeaker").create([{"event": event.id, "name": "Hidden Speaker"}])
        captured = {}

        async def render(self_, request, template, page, rc, ctx, **kwargs):
            captured.update(kwargs)
            return "ok"

        controller = EventController()
        with patch.object(EventController, "_events_shell", new=AsyncMock(return_value=("", {}, {}))), \
                patch.object(EventController, "_events_render", new=render), \
                patch.object(EventController, "_events_current_contact", new=AsyncMock(return_value=None)):
            await controller.event_detail(None, "no-agenda-summit")
        self.assertEqual(captured["speakers"], [])
        self.assertEqual(captured["agenda"], [])
