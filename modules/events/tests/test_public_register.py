# SPDX-License-Identifier: Apache-2.0
"""The public free-registration endpoint admits only what the event actually gives away.

It is unauthenticated, so everything it honours is whatever a script sends. Leaving the ticket
out used to skip the paid-ticket check entirely and register a confirmed attendee (badge, join
link) for a paid event; a ticket outside its sale window was honoured too; and nothing made a
script pay anything per registration.
"""

import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now
from fullfinity.modules.events.routes import events as events_routes
from fullfinity.modules.events.routes.events import EventController


class _Request:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return json.loads(json.dumps(self._body))


class TestPublicRegister(TestCase):
    async def _event(self, *tickets):
        begin = utc_now() + timedelta(days=7)
        event = (await get_model("Event").create([{
            "name": f"Public Conf {uuid.uuid4().hex[:6]}", "state": "Published",
            "mode": "Online", "online_join_url": "https://meet.example/secret",
            "date_begin": begin, "date_end": begin + timedelta(hours=6), "auto_confirm": True,
        }]))[0]
        made = []
        for vals in tickets:
            made.append((await get_model("EventTicket").create([{"event": event.id, **vals}]))[0])
        return event, made

    async def _register(self, event, ticket_id=None, altcha_ok=True, **extra):
        body = {"slug": event.slug, "name": "Sam Rivers",
                "email": f"{uuid.uuid4().hex[:8]}@example.com", "altcha": "proof", **extra}
        if ticket_id is not None:
            body["ticket_id"] = ticket_id
        with patch.object(events_routes, "verify_solution", lambda payload: altcha_ok, create=True):
            return await EventController().events_register(_Request(body))

    async def _registrations(self, event):
        return await get_model("Registration").filter(event=event.id).all()

    async def test_omitting_the_ticket_of_a_paid_event_registers_nobody(self):
        event, _ = await self._event({"name": "Standard", "is_free": False, "price": 250.0})
        with self.assertRaises(UserError):
            await self._register(event)
        self.assertEqual(await self._registrations(event), [], "a paid event was registered for free")

    async def test_another_events_ticket_is_not_honoured(self):
        event, _ = await self._event({"name": "Standard", "is_free": False, "price": 250.0})
        _, (free_elsewhere,) = await self._event({"name": "Free", "is_free": True})
        with self.assertRaises(UserError):
            await self._register(event, ticket_id=free_elsewhere.id)
        self.assertEqual(await self._registrations(event), [])

    async def test_a_ticket_outside_its_sale_window_is_not_honoured(self):
        event, (closed,) = await self._event({
            "name": "Early Bird", "is_free": True, "sale_end": utc_now() - timedelta(days=1),
        })
        with self.assertRaises(UserError):
            await self._register(event, ticket_id=closed.id)
        self.assertEqual(await self._registrations(event), [])

    async def test_a_failed_human_check_registers_nobody(self):
        event, (free,) = await self._event({"name": "Free", "is_free": True})
        with self.assertRaises(UserError):
            await self._register(event, ticket_id=free.id, altcha_ok=False)
        self.assertEqual(await self._registrations(event), [], "registered without the human check")

    async def test_a_free_ticket_on_sale_registers(self):
        event, (free,) = await self._event({"name": "Free", "is_free": True})
        await self._register(event, ticket_id=free.id)
        registrations = await self._registrations(event)
        self.assertEqual(len(registrations), 1)
        self.assertEqual(registrations[0].ticket_id, free.id)

    async def test_an_event_without_tickets_still_registers(self):
        event, _ = await self._event()
        await self._register(event)
        self.assertEqual(len(await self._registrations(event)), 1)


class TestRegistrationNeverAdoptsAnUnsafeContact(TestCase):
    """The attendee for an anonymous registration is `Contact.for_public_submission`.

    It used to be `Contact.filter(email=email).first()` under `elevate()`: whoever typed an
    address had their registration — and the name and phone they typed — hung off the
    matching contact, even one with a login or one belonging to another company.
    """

    # Reuse the fixture helpers without re-running TestPublicRegister's own tests.
    _event = TestPublicRegister._event
    _register = TestPublicRegister._register
    _registrations = TestPublicRegister._registrations

    async def _attendee(self, email, name="Impostor"):
        event, (free,) = await self._event({"name": "Free", "is_free": True})
        await self._register(event, ticket_id=free.id, email=email, name=name)
        (registration,) = await self._registrations(event)
        return registration.attendee_id

    async def test_a_contact_with_a_login_is_never_adopted(self):
        user = (await get_model("User").create(name="Portal Person", email="portal.reg@example.com"))[0]
        self.assertNotEqual(await self._attendee("portal.reg@example.com"), user.contact_id)

    async def test_another_companys_contact_is_never_adopted(self):
        other = (await get_model("Company").create(name="Other Events Co"))[0]
        foreign = (await get_model("Contact").create(
            name="Foreign Guest", email="foreign.reg@example.com", company=other.id))[0]
        self.assertNotEqual(await self._attendee("foreign.reg@example.com"), foreign.id)

    async def test_a_shared_contact_without_a_login_is_reused(self):
        known = (await get_model("Contact").create(name="Returning Guest", email="returning.reg@example.com"))[0]
        self.assertEqual(await self._attendee("Returning.Reg@Example.com"), known.id)
