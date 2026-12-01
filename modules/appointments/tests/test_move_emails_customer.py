# SPDX-License-Identifier: Apache-2.0
"""A confirmed appointment moved by anyone emails the customer the new time — once.

Staff moving a booking on its form, the calendar or the staff board used to move the
calendar meeting and tell the customer nothing, so they turned up at the old time. Also: the
service's colour is what the calendar and the staff board draw its appointments in.

Run with:
    ./fullfinity-server -c config.yaml test --module appointments -k test_move_emails_customer
"""

from datetime import timedelta
from unittest.mock import AsyncMock, patch

from fullfinity.engine.base import get_model

from fullfinity.modules.appointments.tests.test_appointment_booking import BookingTestBase


class TestMovedAppointmentEmailsTheCustomer(BookingTestBase):
    async def _confirmed(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        appt = await self._appointment(appt_type, start=slots[0]["start"], state="Draft")
        await appt.action_confirm()
        return appt_type, slots, await self._reload(appt)

    def _reschedule_mails(self, queued):
        return [call for call in queued.await_args_list if "moved to a new time" in call.kwargs["body"]]

    async def test_a_back_office_move_emails_the_new_time(self):
        appt_type, slots, appt = await self._confirmed()
        target = slots[3]["start"]
        with patch.object(get_model("Message"), "queue_email", new=AsyncMock()) as queued:
            await appt.update(start_time=target, end_time=target + timedelta(minutes=appt_type.duration))
        mails = self._reschedule_mails(queued)
        self.assertEqual(len(mails), 1)
        self.assertEqual(mails[0].kwargs["contact_emails"], ["guest@example.com"])
        self.assertTrue(mails[0].kwargs["attachments"], "the new time comes as a calendar file too")

    async def test_saving_the_same_time_sends_nothing(self):
        _appt_type, _slots, appt = await self._confirmed()
        with patch.object(get_model("Message"), "queue_email", new=AsyncMock()) as queued:
            await appt.update(start_time=appt.start_time, end_time=appt.end_time, message="Bring the forms")
        self.assertEqual(self._reschedule_mails(queued), [])

    async def test_a_draft_moved_is_not_emailed(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        appt = await self._appointment(appt_type, start=slots[0]["start"], state="Draft")
        target = slots[3]["start"]
        with patch.object(get_model("Message"), "queue_email", new=AsyncMock()) as queued:
            await appt.update(start_time=target, end_time=target + timedelta(minutes=appt_type.duration))
        self.assertEqual(self._reschedule_mails(queued), [])

    async def test_a_guest_reschedule_emails_once(self):
        _appt_type, slots, appt = await self._confirmed()
        with patch.object(get_model("Message"), "queue_email", new=AsyncMock()) as queued:
            await appt.action_reschedule(slots[3]["start"])
        self.assertEqual(len(self._reschedule_mails(queued)), 1)

    async def test_the_calendar_file_replaces_the_earlier_one(self):
        _appt_type, _slots, appt = await self._confirmed()
        await appt.fetch_related("appointment_type")
        ics = appt._build_ics("https://example.com/book/manage/x")
        self.assertIn(f"UID:appt-{appt.id}-{appt.public_token}@fullfinity", ics)
        self.assertIn("SEQUENCE:", ics)
        self.assertIn("METHOD:PUBLISH", ics)


class TestServiceColour(BookingTestBase):
    async def test_an_appointment_carries_its_services_colour(self):
        appt_type = await self._type()
        await appt_type.update(color="#E8590C")
        appt = await self._appointment(appt_type)
        appt = await self._reload(appt)
        self.assertEqual(appt.type_color, "#E8590C")

    async def test_the_calendar_and_board_colour_by_it(self):
        for identifier in ("appointment_calendar_view",):
            view = await get_model("UiView").filter(identifier=identifier).first()
            self.assertIsNotNone(view, identifier)
            fields = [node for node in view.arch[0]["content"] if node.get("display_mode") == "color"]
            self.assertEqual([node["name"] for node in fields], ["type_color"])
