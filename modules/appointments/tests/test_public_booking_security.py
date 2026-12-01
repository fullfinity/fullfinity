# SPDX-License-Identifier: Apache-2.0
"""What an anonymous visitor may do through the public booking endpoints.

- The guest manage link cancels/reschedules only a booking that is still open (Draft or
  Confirmed) and starts beyond the service's minimum notice. It used to cancel ANY
  non-cancelled booking — a Completed or No Show one included — and with paid bookings
  the cancel seam refunds the payment: a refund for a service already delivered.
- A reservation needs the single-use proof of work the other public forms require, and
  never hangs the booking off a contact that has a login, or one belonging to another
  company, just because the typed email matches.

Run: ./fullfinity-server -c config.yaml test --module appointments -k test_public_booking_security
"""

import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone

from fullfinity.engine import altcha
from fullfinity.engine.base import get_model, UserError
from fullfinity.modules.appointments.routes.booking import BookingController
from fullfinity.modules.appointments.tests.test_appointment_booking import BookingTestBase


class _FakeRequest:
    def __init__(self, body=None):
        self._body = body or {}

    async def json(self):
        return self._body


def _proof():
    """A solved, unspent ALTCHA payload — what the booking page's widget sends."""
    challenge = altcha.create_challenge(max_number=300)
    for n in range(challenge["maxnumber"] + 1):
        if hashlib.sha256(f"{challenge['salt']}{n}".encode()).hexdigest() == challenge["challenge"]:
            return base64.b64encode(json.dumps({
                "algorithm": challenge["algorithm"], "challenge": challenge["challenge"],
                "number": n, "salt": challenge["salt"], "signature": challenge["signature"],
            }).encode()).decode()
    raise AssertionError("no solution found for challenge")


class TestGuestCancelIsBounded(BookingTestBase):
    async def _cancel(self, appt):
        return await BookingController().book_manage_cancel(_FakeRequest(), appt.public_token)

    async def test_a_completed_booking_cannot_be_cancelled_by_the_guest(self):
        appt = await self._appointment(await self._type(), state="Completed")
        with self.assertRaises(UserError):
            await self._cancel(appt)
        self.assertEqual((await self._reload(appt)).state, "Completed")

    async def test_a_no_show_cannot_be_cancelled_by_the_guest(self):
        appt = await self._appointment(await self._type(), state="No Show")
        with self.assertRaises(UserError):
            await self._cancel(appt)
        self.assertEqual((await self._reload(appt)).state, "No Show")

    async def test_a_past_booking_cannot_be_cancelled_by_the_guest(self):
        start = datetime.combine(self.monday - timedelta(days=14), datetime.min.time()) + timedelta(hours=10)
        appt = await self._appointment(await self._type(), start=start, state="Confirmed")
        with self.assertRaises(UserError):
            await self._cancel(appt)
        self.assertEqual((await self._reload(appt)).state, "Confirmed")

    async def test_a_booking_inside_the_notice_window_cannot_be_cancelled(self):
        appt_type = await self._type(min_notice_hours=24)
        start = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) + timedelta(hours=3)
        appt = await self._appointment(appt_type, start=start, state="Confirmed")
        with self.assertRaises(UserError):
            await self._cancel(appt)
        self.assertEqual((await self._reload(appt)).state, "Confirmed")
        self.assertFalse(await appt.guest_may_change())

    async def test_an_upcoming_booking_is_cancelled(self):
        appt = await self._appointment(await self._type(), state="Confirmed")
        self.assertTrue(await appt.guest_may_change())
        await self._cancel(appt)
        self.assertEqual((await self._reload(appt)).state, "Cancelled")

    async def test_a_completed_booking_cannot_be_rescheduled_by_the_guest(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        appt = await self._appointment(appt_type, start=slots[0]["start"], state="Completed")
        with self.assertRaises(UserError):
            await BookingController().book_manage_reschedule(
                _FakeRequest({"start": slots[2]["start"].isoformat()}), appt.public_token,
            )
        self.assertEqual((await self._reload(appt)).start_time, slots[0]["start"])


class TestPublicReservation(BookingTestBase):
    async def _reserve(self, appt_type, email, proof=True, name="Walk-in Guest", slot=0):
        slots = await self._slots(appt_type)
        body = {
            "slug": appt_type.slug, "start": slots[slot]["start"].isoformat(),
            "name": name, "email": email,
        }
        if proof:
            body["altcha"] = _proof()
        await BookingController().book_reserve(_FakeRequest(body))
        return await self.Appointment.filter(
            appointment_type=appt_type.id, start_time=slots[slot]["start"],
        ).first()

    async def test_a_reservation_without_proof_of_work_is_refused(self):
        appt_type = await self._type(published=True)
        with self.assertRaises(UserError):
            await self._reserve(appt_type, "bot@example.com", proof=False)
        self.assertEqual(await self.Appointment.filter(appointment_type=appt_type.id).count(), 0)

    async def test_a_contact_with_a_login_is_never_adopted(self):
        portal_user = (await self.User.create(name="Portal Person", email="portal.person@example.com"))[0]
        appt_type = await self._type(published=True)
        appt = await self._reserve(appt_type, "portal.person@example.com", name="Impostor")
        self.assertIsNotNone(appt)
        self.assertNotEqual(appt.customer_id, portal_user.contact_id)

    async def test_another_companys_contact_is_never_adopted(self):
        other_company = (await self.Company.create(name="Other Booking Co"))[0]
        foreign = (await self.Contact.create(
            name="Foreign Client", email="foreign.client@example.com", company=other_company.id,
        ))[0]
        appt_type = await self._type(published=True)
        appt = await self._reserve(appt_type, "foreign.client@example.com")
        self.assertIsNotNone(appt)
        self.assertNotEqual(appt.customer_id, foreign.id)

    async def test_a_shared_contact_without_a_login_is_reused(self):
        known = (await self.Contact.create(name="Returning Client", email="returning@example.com"))[0]
        appt_type = await self._type(published=True)
        appt = await self._reserve(appt_type, "Returning@Example.com")
        self.assertEqual(appt.customer_id, known.id)


class TestChosenStaffMustDeliverTheService(BookingTestBase):
    """`staff=` narrows a service to one of ITS staff — it never adds anyone.

    The public slots and reserve routes look up the `staff_id` the visitor sends and pass
    it on. Taken at its word, any user — another company's staff, a portal user, the admin
    — was listed with their free/busy and could be booked into.
    """

    async def _outsider(self):
        return (await self.User.create(
            name="Not On This Service", email="outsider.staff@example.com",
            work_schedule=self.schedule.id, default_company=self.company.id,
        ))[0]

    async def test_slots_for_a_user_outside_the_service_are_empty(self):
        appt_type = await self._type(published=True, assignment="Chosen by Customer")
        outsider = await self._outsider()
        today = datetime.now(timezone.utc).date()
        own = await appt_type.get_available_slots(today, today + timedelta(days=14), staff=self.staff)
        theirs = await appt_type.get_available_slots(today, today + timedelta(days=14), staff=outsider)
        self.assertTrue(own, "the service's own staff member stopped having slots")
        self.assertEqual(theirs, [], "a user who does not deliver this service was offered as staff")

    async def test_a_booking_cannot_name_a_user_outside_the_service(self):
        appt_type = await self._type(published=True, assignment="Chosen by Customer")
        outsider = await self._outsider()
        slots = await self._slots(appt_type)
        member, _end = await appt_type.resolve_booking_slot(slots[0]["start"], staff=outsider)
        self.assertIsNone(member)
