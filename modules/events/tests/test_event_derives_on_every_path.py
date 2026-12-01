# SPDX-License-Identifier: Apache-2.0
"""What an event and a speaker derive holds however they were created — not only on the form.

The URL slug, the event type's defaults (mode, timezone, capacity, auto-confirm) and a
speaker's identity from their contact were all filled by form effects, so an event or a
speaker created through the API, an import or an assistant came out without them. Each is an
editable stored compute now.

Run with:
    ./fullfinity-server -c config.yaml test --module events -k test_event_derives_on_every_path
"""

import uuid
from datetime import datetime, timedelta

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.testing import TestCase


class _EventFixture(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.tag = uuid.uuid4().hex[:6]
        EventType = get_model("EventType")
        cls.webinar = (await EventType.create(
            name=f"Webinar {cls.tag}", default_mode="Online", default_timezone="Asia/Dubai",
            seats_limited=True, default_seats_max=40, auto_confirm=False,
        ))[0]
        cls.meetup = (await EventType.create(
            name=f"Meetup {cls.tag}", default_mode="Hybrid",
            seats_limited=False, default_seats_max=0, auto_confirm=True,
        ))[0]

    async def _event(self, **vals):
        begin = datetime(2027, 1, 10, 9, 0)
        vals.setdefault("name", f"Derive Event {self.tag} {uuid.uuid4().hex[:4]}")
        vals.setdefault("date_begin", begin)
        vals.setdefault("date_end", begin + timedelta(hours=3))
        event = (await get_model("Event").create(**vals))[0]
        return await get_model("Event").filter(id=event.id).first()


class EventSlugTest(_EventFixture):

    async def test_an_api_event_gets_a_slug_from_its_title(self):
        event = await self._event(name=f"Spring Summit {self.tag}")
        self.assertEqual(event.slug, f"spring-summit-{self.tag}")

    async def test_a_given_slug_stands_and_survives_a_rename(self):
        event = await self._event(name=f"Named {self.tag}", slug=f"chosen-{self.tag}")
        self.assertEqual(event.slug, f"chosen-{self.tag}")
        await event.update(name=f"Renamed {self.tag}")
        event = await get_model("Event").filter(id=event.id).first()
        self.assertEqual(event.slug, f"chosen-{self.tag}", "links already shared keep working")

    async def test_the_form_proposes_the_slug(self):
        Event = get_model("Event")
        on_form = await Event.new({"name": f"Form Fair {self.tag}"}, False)
        on_form, changed = await on_form.trigger_ui_effects("name")
        self.assertEqual(on_form.slug, f"form-fair-{self.tag}")
        self.assertIn("slug", changed)


class EventTypeDefaultsTest(_EventFixture):

    async def test_an_api_event_takes_its_types_defaults(self):
        event = await self._event(event_type=self.webinar.id)
        self.assertEqual(event.mode, "Online")
        self.assertEqual(event.timezone, "Asia/Dubai")
        self.assertTrue(event.seats_limited)
        self.assertEqual(event.seats_max, 40)
        self.assertFalse(event.auto_confirm)

    async def test_an_event_without_a_type_keeps_its_defaults(self):
        event = await self._event()
        self.assertEqual(event.mode, "On-site")
        self.assertFalse(event.seats_limited)
        self.assertTrue(event.auto_confirm)

    async def test_what_the_caller_gives_stands(self):
        event = await self._event(event_type=self.webinar.id, mode="Hybrid", seats_max=99)
        self.assertEqual(event.mode, "Hybrid")
        self.assertEqual(event.seats_max, 99)
        self.assertEqual(event.timezone, "Asia/Dubai", "what was not given is still derived")
        await event.update(location="Hall B")
        event = await get_model("Event").filter(id=event.id).first()
        self.assertEqual(event.seats_max, 99)

    async def test_changing_the_type_derives_again(self):
        event = await self._event(event_type=self.webinar.id)
        await event.update(event_type=self.meetup.id)
        event = await get_model("Event").filter(id=event.id).first()
        self.assertEqual(event.mode, "Hybrid")
        self.assertFalse(event.seats_limited)
        self.assertTrue(event.auto_confirm)
        # The meetup names no timezone and no seat count: the event keeps its own.
        self.assertEqual(event.timezone, "Asia/Dubai")
        self.assertEqual(event.seats_max, 40)

    async def test_the_form_derives_the_same_defaults(self):
        event = await self._event()
        on_form = await get_model("Event").new({"id": event.id, "event_type": self.webinar.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("event_type")
        self.assertEqual(on_form.mode, "Online")
        self.assertEqual(on_form.seats_max, 40)
        for field in ("mode", "timezone", "seats_limited", "seats_max", "auto_confirm"):
            self.assertIn(field, changed, f"{field} derived but never reported to the browser")


class EventSettingsDefaultsTest(_EventFixture):
    """"Limit Seats by Default" and "Auto-confirm Free Registrations" in Events settings
    decide what a new event without a type starts with. They used to be shown on the
    settings form and read by nothing: every event started unlimited and auto-confirming
    whatever the settings said."""

    async def _set(self, key, value):
        await set_param(key, "true" if value else "false")
        env = env_ctx.get()
        params_cache.invalidate(env.db_name if env else None)

    async def test_a_new_event_follows_the_settings(self):
        await self._set("events_seats_limited", True)
        await self._set("events_auto_confirm", False)
        try:
            event = await self._event()
            self.assertTrue(event.seats_limited)
            self.assertFalse(event.auto_confirm)
            on_form = await get_model("Event").new({}, False)
            self.assertTrue(on_form.seats_limited, "the new-event form starts from the setting too")
            self.assertFalse(on_form.auto_confirm)
            typed = await self._event(event_type=self.meetup.id)
            self.assertFalse(typed.seats_limited, "an event type's own values still win")
            self.assertTrue(typed.auto_confirm)
        finally:
            await self._set("events_seats_limited", False)
            await self._set("events_auto_confirm", True)


class SpeakerFromContactTest(_EventFixture):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.person = (await get_model("Contact").create(
            name=f"Dr Speaker {cls.tag}", entity_type="Person",
            email=f"speaker-{cls.tag}@example.com", phone="+1 555 0142",
        ))[0]

    async def test_an_api_speaker_takes_the_contacts_identity(self):
        event = await self._event()
        Speaker = get_model("EventSpeaker")
        speaker = (await Speaker.create(event=event.id, contact=self.person.id))[0]
        speaker = await Speaker.filter(id=speaker.id).first()
        self.assertEqual(speaker.name, self.person.name)
        self.assertEqual(speaker.email, self.person.email)
        self.assertEqual(speaker.phone, self.person.phone)

    async def test_a_stated_identity_stands(self):
        event = await self._event()
        Speaker = get_model("EventSpeaker")
        speaker = (await Speaker.create(
            event=event.id, contact=self.person.id, name="Stage Name",
        ))[0]
        speaker = await Speaker.filter(id=speaker.id).first()
        self.assertEqual(speaker.name, "Stage Name")
        self.assertEqual(speaker.email, self.person.email, "a blank is still prefilled")

    async def test_the_form_prefills_a_blank_profile(self):
        event = await self._event()
        Speaker = get_model("EventSpeaker")
        on_form = await Speaker.new({"event": event.id, "contact": self.person.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("contact")
        self.assertEqual(on_form.name, self.person.name)
        self.assertEqual(on_form.email, self.person.email)
        self.assertIn("email", changed)
