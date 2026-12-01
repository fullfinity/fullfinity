# SPDX-License-Identifier: Apache-2.0
"""The freeze on an ended/cancelled event and a closed registration (`_controlled_edits`).

Run as a REAL events role — the harness's ambient elevate() bypasses the freeze — so the
check fires as it does on the form. Both halves: a genuine edit of a frozen record is
refused, and every workflow step that writes on one (cancelling an event and its seats,
resetting it to draft, undoing a check-in, confirming a cancelled registration again) still
goes through.
"""

from datetime import timedelta

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now

ROLE = "events_manager_group"


class _EventLockFixtures(TestCase):
    async def _event(self, state="Published"):
        begin = utc_now() + timedelta(days=7)
        return (await get_model("Event").create([{
            "name": "Locked Conf", "state": state, "mode": "On-site",
            "date_begin": begin, "date_end": begin + timedelta(hours=6),
        }]))[0]

    async def _register(self, event, name, email=None, state="Confirmed"):
        contact = (await get_model("Contact").create(name=name, email=email))[0]
        return (await get_model("Registration").create([{
            "event": event.id, "attendee": contact.id, "state": state, "source": "Backend",
        }]))[0]

    async def _reload(self, model, record):
        return await get_model(model).filter(id=record.id).first()


class TestEventControlledEdits(_EventLockFixtures):
    async def test_ended_event_is_frozen_but_its_page_text_is_not(self):
        Event = get_model("Event")
        event = await self._event(state="Ongoing")
        async with self.act_as_role(ROLE):
            await event.action_mark_done()
            event = await self._reload("Event", event)
            self.assertEqual(event.state, "Done")
            with self.assertRaises(UserError):
                await Event.update([event], date_begin=event.date_begin + timedelta(days=1))
            with self.assertRaises(UserError):
                await event.delete()
            await Event.update([event], description="Thanks to everyone who came.")
        event = await self._reload("Event", event)
        self.assertEqual(event.description, "Thanks to everyone who came.")

    async def test_cancel_then_reset_to_draft(self):
        Event = get_model("Event")
        event = await self._event()
        reg = await self._register(event, "Cancel Me", email="cancel.me@locks.io")
        async with self.act_as_role(ROLE):
            # Cancelling cancels the open registrations (and clears their confirmation stamp)
            # after they have already left Confirmed.
            await event.action_cancel()
            event = await self._reload("Event", event)
            self.assertEqual(event.state, "Cancelled")
            with self.assertRaises(UserError):
                await Event.update([event], location="Somewhere else")
            await event.action_draft()
            event = await self._reload("Event", event)
            self.assertEqual(event.state, "Draft")
            await Event.update([event], location="Somewhere else")
        reg = await self._reload("Registration", reg)
        self.assertEqual(reg.state, "Cancelled")
        self.assertIsNone(reg.confirmation_sent_on)


class TestRegistrationControlledEdits(_EventLockFixtures):
    async def test_attended_registration_is_frozen_and_check_in_can_be_undone(self):
        Registration = get_model("Registration")
        event = await self._event()
        reg = await self._register(event, "Attendee")
        async with self.act_as_role(ROLE):
            await reg.action_check_in()
            reg = await self._reload("Registration", reg)
            self.assertEqual(reg.state, "Attended")
            with self.assertRaises(UserError):
                await Registration.update([reg], attendee_name="Someone Else")
            with self.assertRaises(UserError):
                await reg.delete()
            await reg.action_undo_check_in()
        reg = await self._reload("Registration", reg)
        self.assertEqual(reg.state, "Confirmed")
        self.assertFalse(reg.checked_in)
        self.assertIsNone(reg.checked_in_on)

    async def test_cancelled_registration_is_confirmed_again(self):
        Registration = get_model("Registration")
        event = await self._event()
        reg = await self._register(event, "Waverer", email="waverer@locks.io")
        async with self.act_as_role(ROLE):
            await reg.action_cancel()
            reg = await self._reload("Registration", reg)
            with self.assertRaises(UserError):
                await Registration.update([reg], attendee_email="new@locks.io")
            await reg.action_confirm()
            reg = await self._reload("Registration", reg)
            self.assertEqual(reg.state, "Confirmed")
            await Registration.update([reg], attendee_email="new@locks.io")
        reg = await self._reload("Registration", reg)
        self.assertEqual(reg.attendee_email, "new@locks.io")
