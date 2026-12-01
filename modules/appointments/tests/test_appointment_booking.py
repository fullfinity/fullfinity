# SPDX-License-Identifier: Apache-2.0
"""Booking a slot, and everything that must not go wrong afterwards.

The double-booking guard is the sharpest edge in this module. `_reserve_slot`
takes a row lock on the staff member and re-checks for overlaps *from the
database* — because slot generation is a read that a concurrent booking can
invalidate between "the page showed it as free" and "the row is written". These
tests drive the guard through create, update and reschedule, which are the three
doors into a held slot.

The rest covers the lifecycle: confirm creates the calendar Meeting, cancel
removes it, reschedule re-validates against real availability rather than
trusting the requested time, and a manual-confirmation type holds new bookings
as Draft.

Run with:
    ./fullfinity-server -c config.yaml test --module appointments -k test_appointment_booking
"""

from datetime import date, datetime, timedelta

from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.context import format_locale_ctx
from fullfinity.engine.testing import TestCase

from fullfinity.modules.appointments.tests.test_appointment_slots import SlotTestBase


class BookingTestBase(SlotTestBase):
    async def _appointment(self, appt_type, start=None, state="Confirmed", staff=None, **vals):
        if start is None:
            slots = await self._slots(appt_type)
            start = slots[0]["start"]
        end = start + timedelta(minutes=appt_type.duration or 60)
        base = {
            "appointment_type": appt_type.id,
            "staff": (staff or self.staff).id,
            "customer": self.customer.id,
            "customer_name": "Booked Guest",
            "customer_email": "guest@example.com",
            "start_time": start,
            "end_time": end,
            "state": state,
            "company": self.company.id,
        }
        base.update(vals)
        return (await self.Appointment.create(**base))[0]

    async def _reload(self, appt):
        return await self.Appointment.filter(id=appt.id).first()


class TestDoubleBookingGuard(BookingTestBase):
    async def test_two_bookings_for_the_same_staff_and_time_are_refused(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        start = slots[0]["start"]

        await self._appointment(appt_type, start=start)
        with self.assertRaises(UserError):
            await self._appointment(appt_type, start=start)

    async def test_an_overlapping_booking_is_refused(self):
        """Not just an identical start — any overlap at all."""
        appt_type = await self._type(duration=120, slot_interval=60)
        slots = await self._slots(appt_type)
        start = slots[0]["start"]

        await self._appointment(appt_type, start=start)
        with self.assertRaises(UserError):
            await self._appointment(appt_type, start=start + timedelta(minutes=60))

    async def test_a_touching_booking_is_allowed(self):
        """Back-to-back appointments do not overlap — 10:00–11:00 and 11:00–12:00
        are both bookable."""
        appt_type = await self._type()
        slots = await self._slots(appt_type)

        await self._appointment(appt_type, start=slots[0]["start"])
        second = await self._appointment(appt_type, start=slots[0]["end"])
        self.assertIsNotNone(second.id)

    async def test_a_different_staff_member_may_take_the_same_time(self):
        second_staff = (await self.User.create(
            name="Parallel Staff", email="parallel@example.com",
            state="Activated", active=True,
            work_schedule=self.schedule.id, default_company=self.company.id,
        ))[0]
        appt_type = await self._type(staff=[["link", [self.staff.id, second_staff.id]]])
        slots = await self._slots(appt_type)
        start = slots[0]["start"]

        await self._appointment(appt_type, start=start)
        other = await self._appointment(appt_type, start=start, staff=second_staff)
        self.assertIsNotNone(other.id)

    async def test_a_cancelled_booking_frees_the_slot(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        start = slots[0]["start"]

        first = await self._appointment(appt_type, start=start)
        await first.action_cancel()

        replacement = await self._appointment(appt_type, start=start)
        self.assertIsNotNone(replacement.id)

    async def test_a_draft_booking_still_blocks_the_slot(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        start = slots[0]["start"]

        await self._appointment(appt_type, start=start, state="Draft")
        with self.assertRaises(UserError):
            await self._appointment(appt_type, start=start)

    async def test_moving_an_appointment_onto_a_taken_slot_is_refused(self):
        """The guard has to cover the backend edit path too, not just create."""
        appt_type = await self._type()
        slots = await self._slots(appt_type)

        first = await self._appointment(appt_type, start=slots[0]["start"])
        second = await self._appointment(appt_type, start=slots[1]["start"])

        with self.assertRaises(UserError):
            await second.update(
                start_time=first.start_time,
                end_time=first.end_time,
            )

    async def test_moving_an_appointment_onto_a_free_slot_is_allowed(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        appt = await self._appointment(appt_type, start=slots[0]["start"])

        await appt.update(start_time=slots[3]["start"], end_time=slots[3]["end"])
        self.assertEqual((await self._reload(appt)).start_time, slots[3]["start"])

    async def test_an_appointment_does_not_collide_with_itself_on_edit(self):
        """Excluding the record under edit is what stops a no-op save from
        reporting 'that slot was just taken'."""
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        appt = await self._appointment(appt_type, start=slots[0]["start"])

        await appt.update(customer_name="Renamed Guest")
        self.assertEqual((await self._reload(appt)).customer_name, "Renamed Guest")


class TestBookingCreation(BookingTestBase):
    async def test_a_public_token_is_minted(self):
        """The manage-my-booking link is the guest's only handle on the record,
        so it must always exist and never repeat."""
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        first = await self._appointment(appt_type, start=slots[0]["start"])
        second = await self._appointment(appt_type, start=slots[1]["start"])

        self.assertTrue(first.public_token)
        self.assertTrue(second.public_token)
        self.assertNotEqual(first.public_token, second.public_token)

    async def test_customer_details_are_snapshotted_from_the_contact(self):
        """A historical record must not change when the contact is later edited."""
        contact = (await self.Contact.create(
            name="Snapshot Customer", email="snapshot@example.com", phone="555-0100",
        ))[0]
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        appt = (await self.Appointment.create(
            appointment_type=appt_type.id, staff=self.staff.id, customer=contact.id,
            start_time=slots[0]["start"], end_time=slots[0]["end"],
            state="Confirmed", company=self.company.id,
        ))[0]

        appt = await self._reload(appt)
        self.assertEqual(appt.customer_name, "Snapshot Customer")
        self.assertEqual(appt.customer_email, "snapshot@example.com")
        self.assertEqual(appt.customer_phone, "555-0100")

    async def test_supplied_details_are_not_overwritten_by_the_contact(self):
        """A guest booking under a different name than the contact on file keeps
        what they typed."""
        contact = (await self.Contact.create(name="On File", email="onfile@example.com"))[0]
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        appt = (await self.Appointment.create(
            appointment_type=appt_type.id, staff=self.staff.id, customer=contact.id,
            customer_name="As Typed", customer_email="astyped@example.com",
            start_time=slots[0]["start"], end_time=slots[0]["end"],
            state="Confirmed", company=self.company.id,
        ))[0]

        appt = await self._reload(appt)
        self.assertEqual(appt.customer_name, "As Typed")

    async def test_the_display_name_combines_guest_and_service(self):
        appt_type = await self._type(name="Dental Checkup")
        appt = await self._appointment(appt_type, customer_name="Ada Lovelace")
        self.assertEqual((await self._reload(appt)).name, "Ada Lovelace · Dental Checkup")


class TestFinalizeBooking(BookingTestBase):
    async def test_an_automatic_type_confirms_immediately(self):
        appt_type = await self._type(requires_confirmation=False)
        appt = await self._appointment(appt_type, state="Draft")

        result = await appt.finalize_booking()

        self.assertEqual((await self._reload(appt)).state, "Confirmed")
        self.assertTrue(result["ok"])
        self.assertFalse(result["needs_confirmation"])

    async def test_a_manual_type_stays_draft(self):
        """The business wants to vet these bookings; auto-confirming would
        promise the customer something staff never agreed to."""
        appt_type = await self._type(requires_confirmation=True)
        appt = await self._appointment(appt_type, state="Draft")

        result = await appt.finalize_booking()

        self.assertEqual((await self._reload(appt)).state, "Draft")
        self.assertTrue(result["needs_confirmation"])

    async def test_the_result_carries_the_guest_manage_link(self):
        appt_type = await self._type()
        appt = await self._appointment(appt_type, state="Draft")
        result = await appt.finalize_booking()
        self.assertIn(appt.public_token, result["manage_url"])

    async def test_a_free_booking_never_requires_payment(self):
        """The `requires_payment` seam must answer False for a free service —
        with or without the paid add-on installed, since a zero-price booking has
        nothing to charge for.

        Deliberately NOT asserting that a *priced* type is free here: this module
        alone always answers False, but `appointments_ecommerce` overrides the
        seam, and a full-suite run installs it. The priced case belongs to the
        add-on's own suite, which tests both directions."""
        appt_type = await self._type(price=0.0)
        appt = await self._appointment(appt_type, state="Draft")
        self.assertFalse(await appt.requires_payment())


class TestConfirmAndCancel(BookingTestBase):
    async def test_confirming_creates_the_calendar_meeting(self):
        appt_type = await self._type()
        appt = await self._appointment(appt_type, state="Draft")

        await appt.action_confirm()

        appt = await self._reload(appt)
        self.assertEqual(appt.state, "Confirmed")
        self.assertIsNotNone(appt.confirmed_on)
        self.assertIsNotNone(appt.meeting_id, "a confirmed appointment belongs on a calendar")

    async def test_confirming_twice_does_not_create_a_second_meeting(self):
        appt_type = await self._type()
        appt = await self._appointment(appt_type, state="Draft")
        await appt.action_confirm()
        meeting_id = (await self._reload(appt)).meeting_id

        await (await self._reload(appt)).action_confirm()
        self.assertEqual((await self._reload(appt)).meeting_id, meeting_id)

    async def test_a_video_call_gets_a_link(self):
        appt_type = await self._type(location_type="Video Call")
        appt = await self._appointment(appt_type, state="Draft")
        await appt.action_confirm()

        appt = await self._reload(appt)
        self.assertTrue(appt.location, "a video appointment needs somewhere to join")

    async def test_an_in_person_type_uses_its_address(self):
        appt_type = await self._type(location_type="In Person", location="12 High Street")
        appt = await self._appointment(appt_type, state="Draft")
        await appt.action_confirm()

        self.assertEqual((await self._reload(appt)).location, "12 High Street")

    async def test_cancelling_records_the_reason_and_removes_the_meeting(self):
        appt_type = await self._type()
        appt = await self._appointment(appt_type, state="Draft")
        await appt.action_confirm()
        meeting_id = (await self._reload(appt)).meeting_id

        await (await self._reload(appt)).action_cancel(reason="Customer unwell")

        appt = await self._reload(appt)
        self.assertEqual(appt.state, "Cancelled")
        self.assertIsNotNone(appt.cancelled_on)
        self.assertEqual(appt.cancel_reason, "Customer unwell")
        self.assertIsNone(appt.meeting_id, "the calendar entry must not linger")

        Meeting = get_model("Meeting")
        self.assertIsNone(await Meeting.filter(id=meeting_id).first())

    async def test_cancelling_twice_is_harmless(self):
        appt_type = await self._type()
        appt = await self._appointment(appt_type)
        await appt.action_cancel()
        await (await self._reload(appt)).action_cancel()
        self.assertEqual((await self._reload(appt)).state, "Cancelled")

    async def test_reconfirming_a_cancelled_booking_rechecks_the_slot(self):
        """Un-cancelling must not walk over a replacement booking that took the
        freed slot in the meantime."""
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        start = slots[0]["start"]

        original = await self._appointment(appt_type, start=start)
        await original.action_cancel()
        await self._appointment(appt_type, start=start)

        with self.assertRaises(UserError):
            await (await self._reload(original)).action_confirm()

    async def test_completed_and_no_show_transitions(self):
        appt_type = await self._type()
        appt = await self._appointment(appt_type)
        await appt.action_mark_completed()
        self.assertEqual((await self._reload(appt)).state, "Completed")

        await (await self._reload(appt)).action_mark_no_show()
        self.assertEqual((await self._reload(appt)).state, "No Show")


class TestReschedule(BookingTestBase):
    async def test_rescheduling_moves_the_appointment_and_its_meeting(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        appt = await self._appointment(appt_type, start=slots[0]["start"], state="Draft")
        await appt.action_confirm()

        target = slots[4]["start"]
        await (await self._reload(appt)).action_reschedule(target)

        appt = await self._reload(appt)
        self.assertEqual(appt.start_time, target)

        Meeting = get_model("Meeting")
        meeting = await Meeting.filter(id=appt.meeting_id).first()
        self.assertEqual(meeting.start_time, target)

    async def test_rescheduling_onto_a_time_that_is_not_offered_is_refused(self):
        """The requested time is re-validated against real availability — a
        client cannot move a booking to 3am by asking nicely."""
        appt_type = await self._type()
        appt = await self._appointment(appt_type)
        midnight = datetime.combine(self.monday, datetime.min.time())

        with self.assertRaises(UserError):
            await appt.action_reschedule(midnight)

    async def test_rescheduling_onto_a_taken_slot_is_refused(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        appt = await self._appointment(appt_type, start=slots[0]["start"])
        await self._appointment(appt_type, start=slots[2]["start"])

        with self.assertRaises(UserError):
            await (await self._reload(appt)).action_reschedule(slots[2]["start"])

    async def test_rescheduling_can_reassign_staff(self):
        second_staff = (await self.User.create(
            name="Cover Staff", email="cover@example.com",
            state="Activated", active=True,
            work_schedule=self.schedule.id, default_company=self.company.id,
        ))[0]
        appt_type = await self._type(staff=[["link", [self.staff.id, second_staff.id]]])
        slots = await self._slots(appt_type)
        appt = await self._appointment(appt_type, start=slots[0]["start"])

        await (await self._reload(appt)).action_reschedule(slots[2]["start"], staff=second_staff)

        appt = await self._reload(appt)
        self.assertEqual(appt.staff_id, second_staff.id)


class TestAppointmentTypeConfig(SlotTestBase):
    async def test_the_slug_is_generated_from_the_name(self):
        appt_type = await self._type(name="Initial Consultation")
        self.assertEqual(appt_type.slug, "initial-consultation")

    async def test_slugs_are_made_unique(self):
        """Two services named the same must not fight over /book/<slug>."""
        first = await self._type(name="Product Demo")
        second = await self._type(name="Product Demo")
        self.assertEqual(first.slug, "product-demo")
        self.assertEqual(second.slug, "product-demo-2")

    async def test_a_supplied_slug_is_normalised(self):
        appt_type = await self._type(name="Anything", slug="My Fancy Slug!")
        self.assertEqual(appt_type.slug, "my-fancy-slug")

    async def test_a_name_with_no_usable_characters_still_slugs(self):
        appt_type = await self._type(name="!!!")
        self.assertTrue(appt_type.slug, "a blank slug would break the public URL")

    async def test_the_public_url_is_absolute(self):
        """It is copied out of the form and pasted into an email, so it must be
        prefixed with the configured base URL rather than a bare path."""
        from fullfinity.engine.base import get_base_url

        appt_type = await self._type(name="Strategy Call")
        await appt_type.hydrate_calculated_fields(only_fields={"public_url"})
        self.assertEqual(appt_type.public_url, f"{await get_base_url()}/book/strategy-call")

    async def test_a_type_with_no_slug_has_no_booking_link(self):
        """Rather than emitting a link to /book/ that 404s."""
        appt_type = await self._type(name="Linkless")
        await appt_type.update(slug="")
        fresh = await self.AppointmentType.filter(id=appt_type.id).first()
        await fresh.hydrate_calculated_fields(only_fields={"public_url"})
        self.assertEqual(fresh.public_url, "")

    async def test_zero_duration_is_refused(self):
        with self.assertRaises(ValidationError):
            await self._type(name="Instant", duration=0)

    async def test_zero_slot_interval_is_refused(self):
        with self.assertRaises(ValidationError):
            await self._type(name="No Grid", slot_interval=0)

    async def test_zero_booking_window_is_refused(self):
        with self.assertRaises(ValidationError):
            await self._type(name="No Window", max_advance_days=0)

    async def test_appointment_count_tracks_bookings(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        for slot in slots[:2]:
            await self.Appointment.create(
                appointment_type=appt_type.id, staff=self.staff.id, customer=self.customer.id,
                customer_name="Counted", customer_email="counted@example.com",
                start_time=slot["start"], end_time=slot["end"],
                state="Confirmed", company=self.company.id,
            )
        fresh = await self.AppointmentType.filter(id=appt_type.id).first()
        await fresh.hydrate_calculated_fields(only_fields={"appointment_count"})
        self.assertEqual(fresh.appointment_count, 2)


class TestCustomerTimezone(BookingTestBase):
    """The booking page shows times in the customer's zone, not the business's.

    Slots are UTC; the service declares the zone its hours are written in; the customer
    reads them in whatever zone their browser (or their pick) says. The day a slot falls on
    is decided in the customer's zone too, and the zone they booked in is what their
    confirmation and manage page speak.
    """

    async def test_slots_are_labelled_in_the_visitors_zone(self):
        # Service in UTC, 09:00–17:00; a visitor in Singapore (UTC+8) reads 17:00–01:00.
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        days = appt_type.group_slots(slots, False, "Asia/Singapore", locale_tag="en_GB")
        labels = [s["label"] for d in days for s in d["slots"]]
        self.assertEqual(labels[0], "17:00")
        self.assertIn("00:00", labels)

    async def test_the_day_is_decided_in_the_visitors_zone(self):
        # The 16:00 UTC slot is 00:00 the NEXT day in Singapore, so it moves to that day —
        # and a calendar range ending on the service's day drops it rather than misfiling it.
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        days = appt_type.group_slots(slots, False, "Asia/Singapore", locale_tag="en_GB")
        self.assertEqual(len(days), 2)
        self.assertEqual(days[1]["slots"][0]["label"], "00:00")
        clipped = appt_type.group_slots(
            slots, False, "Asia/Singapore", day_from=self.monday, day_to=self.monday, locale_tag="en_GB",
        )
        self.assertEqual(len(clipped), 1)
        self.assertNotIn("00:00", [s["label"] for s in clipped[0]["slots"]])

    async def test_labels_follow_the_readers_locale(self):
        """The same 09:00 slot reads "9:00 AM" to an American and "09:00" to a Briton, and
        the day reads in each one's own order."""
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        us = appt_type.group_slots(slots, False, "UTC", locale_tag="en_US")
        gb = appt_type.group_slots(slots, False, "UTC", locale_tag="en_GB")
        self.assertEqual(us[0]["slots"][0]["label"].replace("\u202f", " "), "9:00 AM")
        self.assertEqual(gb[0]["slots"][0]["label"], "09:00")
        self.assertNotEqual(us[0]["label"], gb[0]["label"], "day label follows the locale's order")

    async def test_an_unknown_zone_falls_back_to_the_services(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        days = appt_type.group_slots(slots, False, "Not/AZone", locale_tag="en_GB")
        self.assertEqual(days[0]["slots"][0]["label"], "09:00")
        self.assertEqual(appt_type.display_zone("Not/AZone").zone, "UTC")
        self.assertEqual(appt_type.display_zone(None).zone, "UTC")

    async def test_the_confirmation_speaks_the_zone_the_customer_booked_in(self):
        appt_type = await self._type()
        appt = await self._appointment(appt_type, customer_timezone="Asia/Singapore")
        await appt.fetch_related("appointment_type")
        token = format_locale_ctx.set("en_GB")
        try:
            self.assertTrue(appt._local_display().endswith("17:00 (Asia/Singapore)"))
            # A backend booking has no customer zone: the service's own is what it speaks.
            start = (await self._slots(appt_type))[0]["start"]  # the next free slot
            backend = await self._appointment(appt_type, start=start)
            await backend.fetch_related("appointment_type")
            self.assertTrue(backend._local_display().endswith(f"{start:%H:%M} (UTC)"))
        finally:
            format_locale_ctx.reset(token)

    async def test_the_confirmation_is_written_in_the_readers_form(self):
        """Weekday and month in the reader's language and order — not `%A %d %B` English."""
        appt_type = await self._type()
        appt = await self._appointment(appt_type, customer_timezone="Asia/Singapore")
        await appt.fetch_related("appointment_type")
        shown = {}
        for tag in ("en_US", "de_DE"):
            token = format_locale_ctx.set(tag)
            try:
                shown[tag] = appt._local_display().replace("\u202f", " ")
            finally:
                format_locale_ctx.reset(token)
        self.assertIn("5:00 PM", shown["en_US"])
        self.assertIn("17:00", shown["de_DE"])
        self.assertNotEqual(shown["en_US"], shown["de_DE"])


class TestServiceDeletion(TestCase):
    async def test_deleting_a_service_never_deletes_its_bookings(self):
        """The service relation shipped CASCADE: deleting an appointment type silently
        deleted every booking made for it. The delete is refused while bookings exist."""
        self.assertEqual(
            get_model("Appointment")._fields["appointment_type"].on_delete, "RESTRICT"
        )


class TestMeetingFollowsTheAppointment(BookingTestBase):
    """An appointment moved in the back office — on its form, the calendar or the staff
    board — takes its calendar meeting with it. Only a guest's reschedule used to, so a
    dragged appointment left the staff member's calendar showing the old time."""

    async def test_moving_the_time_moves_the_meeting(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        appt = await self._appointment(appt_type, start=slots[0]["start"], state="Draft")
        await appt.action_confirm()
        appt = await self._reload(appt)

        target = slots[3]["start"]
        await appt.update(start_time=target, end_time=target + timedelta(minutes=appt_type.duration))

        meeting = await get_model("Meeting").filter(id=appt.meeting_id).first()
        self.assertEqual(meeting.start_time, target)
        self.assertEqual(meeting.end_time, target + timedelta(minutes=appt_type.duration))

    async def test_handing_it_to_a_colleague_moves_the_meeting_to_them(self):
        appt_type = await self._type()
        appt = await self._appointment(appt_type, state="Draft")
        await appt.action_confirm()
        appt = await self._reload(appt)
        colleague = (await get_model("User").create(
            name="Colleague Booker", email=f"colleague-{appt.id}@example.com",
        ))[0]

        await appt.update(staff=colleague.id)

        meeting = await get_model("Meeting").filter(id=appt.meeting_id).first()
        self.assertEqual(meeting.organizer_id, colleague.id)


class TestConfirmationMessage(BookingTestBase):
    """A service's Confirmation Message is "shown to the customer once their booking is
    confirmed". It was stored and shown to nobody."""

    async def test_a_confirmed_booking_returns_the_message_and_emails_it(self):
        from unittest.mock import AsyncMock, patch

        appt_type = await self._type(confirmation_message="Please arrive 10 minutes early.")
        appt = await self._appointment(appt_type, state="Draft")
        Message = get_model("Message")
        with patch.object(Message, "queue_email", new=AsyncMock()) as queued:
            result = await appt.finalize_booking()
        self.assertEqual(result["state"], "Confirmed")
        self.assertEqual(result["confirmation_message"], "Please arrive 10 minutes early.")
        self.assertTrue(queued.await_args_list, "a confirmed booking emails the guest")
        self.assertIn("Please arrive 10 minutes early.", queued.await_args_list[0].kwargs["body"])

    async def test_a_booking_waiting_for_confirmation_does_not_show_it_yet(self):
        appt_type = await self._type(
            confirmation_message="Please arrive 10 minutes early.", requires_confirmation=True,
        )
        appt = await self._appointment(appt_type, state="Draft")
        result = await appt.finalize_booking()
        self.assertEqual(result["state"], "Draft")
        self.assertEqual(result["confirmation_message"], "")
