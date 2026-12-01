# SPDX-License-Identifier: Apache-2.0
"""The availability engine — what times are genuinely bookable.

`get_available_slots` is the single source of truth shared by the public booking
page, the backend, and the server-side re-validation on reserve. Everything that
can go wrong here is customer-visible in an expensive way: offering a slot that
is already taken produces a double-booking, and wrongly withholding slots looks
like the business is closed.

The engine composes several independent rules — the staff member's weekly
schedule, an optional type-level schedule, existing appointments, calendar busy
time, holidays, buffers, minimum notice and the booking window — so these tests
isolate one rule at a time and then check they compose.

All times are stored naive UTC; the type's timezone only governs how the weekly
schedule's local hours are projected onto the clock.

Run with:
    ./fullfinity-server -c config.yaml test --module appointments -k test_appointment_slots
"""

from datetime import date, datetime, timedelta

from fullfinity.engine.base import ValidationError, get_model
from fullfinity.engine.testing import TestCase


class SlotTestBase(TestCase):
    """A staff member working Mon–Fri 09:00–17:00 UTC, and a 60-minute service."""

    async def setUp(self):
        self.AppointmentType = get_model("AppointmentType")
        self.Appointment = get_model("Appointment")
        self.WorkSchedule = get_model("WorkSchedule")
        self.WorkScheduleLine = get_model("WorkScheduleLine")
        self.User = get_model("User")
        self.Company = get_model("Company")

        self.Contact = get_model("Contact")
        self.company = await self.Company.filter().first()
        # `customer` is required on Appointment — the public booking route
        # creates/reuses a Contact by email, so fixtures must supply one too.
        self.customer = (await self.Contact.create(name="Booking Customer"))[0]
        self.schedule = (await self.WorkSchedule.create(
            name="Appointments Mon-Fri 9-17", company=self.company,
        ))[0]
        for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"):
            await self.WorkScheduleLine.create(
                schedule=self.schedule.id, day_of_week=day, start_time=9.0, end_time=17.0,
            )

        self.staff = (await self.User.create(
            name="Dr Availability", email="availability@example.com",
            state="Activated", active=True,
            work_schedule=self.schedule.id, default_company=self.company.id,
        ))[0]

        # A Monday comfortably inside the default booking window and past the
        # minimum-notice cutoff, so neither rule interferes unless a test wants it.
        today = date.today()
        self.monday = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
        while self.monday.weekday() != 0:
            self.monday += timedelta(days=1)

    async def _type(self, **vals):
        vals.setdefault("name", "Consultation")
        vals.setdefault("duration", 60)
        vals.setdefault("slot_interval", 60)
        vals.setdefault("timezone", "UTC")
        vals.setdefault("company", self.company.id)
        vals.setdefault("staff", [["link", [self.staff.id]]])
        appt_type = (await self.AppointmentType.create(**vals))[0]
        return await self.AppointmentType.filter(id=appt_type.id).first()

    async def _slots(self, appt_type, day=None):
        day = day or self.monday
        return await appt_type.get_available_slots(day, day)

    def _starts(self, slots):
        return [s["start"] for s in slots]

    async def _book(self, appt_type, start_hour, duration_minutes=60, state="Confirmed"):
        start = datetime.combine(self.monday, datetime.min.time()) + timedelta(hours=start_hour)
        return (await self.Appointment.create(
            appointment_type=appt_type.id, staff=self.staff.id,
            customer=self.customer.id,
            customer_name="Existing Booking", customer_email="booked@example.com",
            start_time=start, end_time=start + timedelta(minutes=duration_minutes),
            state=state, company=self.company.id,
        ))[0]


class TestSlotGeneration(SlotTestBase):
    async def test_a_working_day_yields_slots_across_the_whole_shift(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        hours = [s["start"].hour for s in slots]
        self.assertEqual(hours, [9, 10, 11, 12, 13, 14, 15, 16], "09:00–17:00 at 60-min steps")

    async def test_a_non_working_day_yields_nothing(self):
        appt_type = await self._type()
        sunday = self.monday - timedelta(days=1)
        self.assertEqual(await self._slots(appt_type, sunday), [])

    async def test_the_interval_controls_start_time_granularity(self):
        appt_type = await self._type(duration=60, slot_interval=30)
        slots = await self._slots(appt_type)
        starts = [(s["start"].hour, s["start"].minute) for s in slots]
        self.assertIn((9, 0), starts)
        self.assertIn((9, 30), starts)
        self.assertEqual(starts[-1], (16, 0), "the last slot must still fit before 17:00")

    async def test_a_slot_that_would_overrun_the_shift_is_not_offered(self):
        """A 90-minute service in a 09:00–17:00 day cannot start at 16:00."""
        appt_type = await self._type(duration=90, slot_interval=60)
        slots = await self._slots(appt_type)
        self.assertEqual(slots[-1]["start"].hour, 15, "15:00 + 90min = 16:30, fits; 16:00 does not")

    async def test_slot_end_reflects_the_duration(self):
        appt_type = await self._type(duration=45, slot_interval=60)
        slots = await self._slots(appt_type)
        first = slots[0]
        self.assertEqual((first["end"] - first["start"]), timedelta(minutes=45))

    async def test_a_staff_member_with_no_schedule_offers_nothing(self):
        """Availability is derived from working hours; without them there is no
        basis to offer any time at all."""
        loner = (await self.User.create(
            name="No Schedule", email="noschedule@example.com",
            state="Activated", active=True, default_company=self.company.id,
        ))[0]
        appt_type = await self._type(staff=[["link", [loner.id]]])
        self.assertEqual(await self._slots(appt_type), [])

    async def test_a_type_level_schedule_narrows_the_staff_hours(self):
        """The type schedule replaces the member's own hours for this service —
        a clinic that only does consultations in the morning."""
        morning = (await self.WorkSchedule.create(
            name="Mornings Only", company=self.company,
        ))[0]
        await self.WorkScheduleLine.create(
            schedule=morning.id, day_of_week="Monday", start_time=9.0, end_time=12.0,
        )
        appt_type = await self._type(schedule=morning.id)
        hours = [s["start"].hour for s in await self._slots(appt_type)]
        self.assertEqual(hours, [9, 10, 11])

    async def test_each_staff_member_contributes_their_own_slots(self):
        second = (await self.User.create(
            name="Second Practitioner", email="second@example.com",
            state="Activated", active=True,
            work_schedule=self.schedule.id, default_company=self.company.id,
        ))[0]
        appt_type = await self._type(staff=[["link", [self.staff.id, second.id]]])
        slots = await self._slots(appt_type)

        by_staff = {}
        for s in slots:
            by_staff.setdefault(s["staff"].id, []).append(s["start"])
        self.assertEqual(set(by_staff), {self.staff.id, second.id})
        self.assertEqual(len(by_staff[self.staff.id]), len(by_staff[second.id]))

    async def test_restricting_to_one_staff_member(self):
        second = (await self.User.create(
            name="Other Practitioner", email="other@example.com",
            state="Activated", active=True,
            work_schedule=self.schedule.id, default_company=self.company.id,
        ))[0]
        appt_type = await self._type(staff=[["link", [self.staff.id, second.id]]])
        slots = await appt_type.get_available_slots(self.monday, self.monday, staff=second)
        self.assertTrue(slots)
        self.assertEqual({s["staff"].id for s in slots}, {second.id})

    async def test_an_inactive_staff_member_is_dropped(self):
        retired = (await self.User.create(
            name="Retired", email="retired@example.com",
            state="Activated", active=False,
            work_schedule=self.schedule.id, default_company=self.company.id,
        ))[0]
        appt_type = await self._type(staff=[["link", [self.staff.id, retired.id]]])
        slots = await self._slots(appt_type)
        self.assertNotIn(retired.id, {s["staff"].id for s in slots})


class TestExistingBookingsBlockSlots(SlotTestBase):
    async def test_a_confirmed_appointment_removes_its_slot(self):
        appt_type = await self._type()
        await self._book(appt_type, 11)

        hours = [s["start"].hour for s in await self._slots(appt_type)]
        self.assertNotIn(11, hours)
        self.assertIn(10, hours)
        self.assertIn(12, hours)

    async def test_a_cancelled_appointment_frees_its_slot(self):
        appt_type = await self._type()
        appt = await self._book(appt_type, 11)
        await appt.action_cancel()

        hours = [s["start"].hour for s in await self._slots(appt_type)]
        self.assertIn(11, hours)

    async def test_a_draft_appointment_still_holds_the_slot(self):
        """A booking awaiting manual confirmation has to hold its time, or two
        customers are told the same slot is theirs."""
        appt_type = await self._type()
        await self._book(appt_type, 11, state="Draft")

        hours = [s["start"].hour for s in await self._slots(appt_type)]
        self.assertNotIn(11, hours)

    async def test_a_long_appointment_blocks_every_slot_it_covers(self):
        appt_type = await self._type()
        await self._book(appt_type, 10, duration_minutes=180)

        hours = [s["start"].hour for s in await self._slots(appt_type)]
        for blocked in (10, 11, 12):
            self.assertNotIn(blocked, hours)
        self.assertIn(13, hours)

    async def test_one_staff_members_booking_does_not_block_another(self):
        second = (await self.User.create(
            name="Unbooked", email="unbooked@example.com",
            state="Activated", active=True,
            work_schedule=self.schedule.id, default_company=self.company.id,
        ))[0]
        appt_type = await self._type(staff=[["link", [self.staff.id, second.id]]])
        await self._book(appt_type, 11)

        slots = await self._slots(appt_type)
        at_eleven = {s["staff"].id for s in slots if s["start"].hour == 11}
        self.assertEqual(at_eleven, {second.id})


class TestBuffers(SlotTestBase):
    """Buffers pad the footprint of the slot being OFFERED, not the appointments
    already booked. So `buffer_after` withholds candidates that sit *before* an
    existing booking (their own cleanup time would run into it), and
    `buffer_before` withholds candidates that sit *after* one. Set as a pair —
    the normal case — that produces a clear gap on both sides."""

    async def test_a_buffer_after_withholds_the_slot_preceding_a_booking(self):
        """A 10:00 appointment plus 60 minutes of cleanup runs to 12:00, which
        collides with the 11:00 booking — so 10:00 is not offered."""
        appt_type = await self._type(buffer_after=60)
        await self._book(appt_type, 11)

        hours = [s["start"].hour for s in await self._slots(appt_type)]
        self.assertNotIn(11, hours, "the booked slot itself is gone")
        self.assertNotIn(10, hours, "its trailing buffer would run into the 11:00 booking")
        self.assertIn(9, hours)

    async def test_a_buffer_before_withholds_the_slot_following_a_booking(self):
        """A 12:00 appointment needs 60 minutes of prep from 11:00, which
        collides with the 11:00 booking — so 12:00 is not offered."""
        appt_type = await self._type(buffer_before=60)
        await self._book(appt_type, 11)

        hours = [s["start"].hour for s in await self._slots(appt_type)]
        self.assertNotIn(12, hours, "its leading buffer would run into the 11:00 booking")
        self.assertIn(10, hours)

    async def test_buffers_set_as_a_pair_clear_both_sides(self):
        appt_type = await self._type(buffer_before=60, buffer_after=60)
        await self._book(appt_type, 12)

        hours = [s["start"].hour for s in await self._slots(appt_type)]
        for blocked in (11, 12, 13):
            self.assertNotIn(blocked, hours)
        self.assertIn(10, hours)
        self.assertIn(14, hours)

    async def test_a_one_sided_buffer_after_does_not_protect_an_existing_booking(self):
        """Documents a real asymmetry rather than the ideal.

        `buffer_after`'s hint reads "Free gap kept after each appointment", but
        the check only pads the candidate being offered — an appointment already
        on the books contributes its raw interval, without its own trailing
        buffer. So with only `buffer_after` set, the slot immediately following
        an existing booking is still offered, and the cleanup gap that booking
        was promised never materialises.

        Setting `buffer_before` as well closes it (see the pair test above). If
        the engine is changed to pad busy intervals too, invert this test."""
        appt_type = await self._type(buffer_after=60, buffer_before=0)
        await self._book(appt_type, 11)

        hours = [s["start"].hour for s in await self._slots(appt_type)]
        self.assertIn(
            12, hours,
            "12:00 is offered even though the 11:00 booking was promised 60 minutes after it",
        )

    async def test_no_buffer_leaves_adjacent_slots_bookable(self):
        appt_type = await self._type(buffer_before=0, buffer_after=0)
        await self._book(appt_type, 11)

        hours = [s["start"].hour for s in await self._slots(appt_type)]
        self.assertIn(10, hours)
        self.assertIn(12, hours)


class TestNoticeAndWindow(SlotTestBase):
    async def test_minimum_notice_hides_imminent_slots(self):
        """A same-day booking two minutes from now is not a real offer."""
        appt_type = await self._type(min_notice_hours=24 * 30)
        self.assertEqual(await self._slots(appt_type), [])

    async def test_zero_notice_offers_everything_in_the_window(self):
        appt_type = await self._type(min_notice_hours=0)
        self.assertTrue(await self._slots(appt_type))

    async def test_the_booking_window_caps_how_far_ahead_slots_appear(self):
        appt_type = await self._type(max_advance_days=1)
        far = self.monday + timedelta(days=60)
        while far.weekday() > 4:
            far += timedelta(days=1)
        self.assertEqual(
            await self._slots(appt_type, far), [],
            "a date beyond the booking window must offer nothing",
        )

    async def test_a_date_inside_the_window_still_offers_slots(self):
        appt_type = await self._type(max_advance_days=365)
        self.assertTrue(await self._slots(appt_type))


class TestHolidays(SlotTestBase):
    async def test_a_full_day_closure_removes_the_day(self):
        Holiday = get_model("WorkScheduleHoliday")
        await Holiday.create(
            name="Public Holiday", schedule=self.schedule.id,
            date_from=self.monday, date_to=self.monday,
        )
        appt_type = await self._type()
        self.assertEqual(await self._slots(appt_type), [])

    async def test_a_closure_on_another_day_is_irrelevant(self):
        Holiday = get_model("WorkScheduleHoliday")
        other = self.monday + timedelta(days=1)
        await Holiday.create(
            name="Tuesday Closure", schedule=self.schedule.id,
            date_from=other, date_to=other,
        )
        appt_type = await self._type()
        self.assertTrue(await self._slots(appt_type))


class TestTimezones(SlotTestBase):
    async def test_local_working_hours_are_projected_onto_utc(self):
        """The schedule says 09:00–17:00; in New York that is 13:00/14:00 UTC
        depending on daylight saving. Slots are stored UTC, so the first offered
        start must not be 09:00 UTC."""
        appt_type = await self._type(timezone="America/New York")
        slots = await self._slots(appt_type)
        self.assertTrue(slots)
        self.assertIn(slots[0]["start"].hour, (13, 14))

    async def test_an_unknown_timezone_is_refused(self):
        """The timezone is a choice from the shared list, so a typo cannot be stored — and
        the availability maths never has to guess what it meant."""
        with self.assertRaises(ValidationError):
            await self._type(timezone="Not/AZone")

    async def test_a_blank_timezone_falls_back_to_utc(self):
        """A type with no timezone (a legacy row cleared by migration) must not take the
        booking page down."""
        appt_type = await self._type()
        await self.env.conn.execute(
            "UPDATE appointmenttype SET timezone = NULL WHERE id = $1", appt_type.id
        )
        appt_type = await get_model("AppointmentType").filter(id=appt_type.id).first()
        slots = await self._slots(appt_type)
        self.assertTrue(slots)
        self.assertEqual(slots[0]["start"].hour, 9)


class TestResolveBookingSlot(SlotTestBase):
    """The authoritative server-side re-check — a client must never be able to
    conjure a slot that isn't genuinely offered."""

    async def test_an_offered_slot_resolves(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        member, end = await appt_type.resolve_booking_slot(slots[0]["start"])
        self.assertIsNotNone(member)
        self.assertEqual(end, slots[0]["end"])

    async def test_a_time_outside_working_hours_is_refused(self):
        appt_type = await self._type()
        midnight = datetime.combine(self.monday, datetime.min.time())
        member, end = await appt_type.resolve_booking_slot(midnight)
        self.assertIsNone(member)
        self.assertIsNone(end)

    async def test_a_misaligned_start_is_refused(self):
        """09:17 is not on the offered grid even though it is inside the shift."""
        appt_type = await self._type()
        odd = datetime.combine(self.monday, datetime.min.time()) + timedelta(hours=9, minutes=17)
        member, _ = await appt_type.resolve_booking_slot(odd)
        self.assertIsNone(member)

    async def test_an_already_booked_slot_is_refused(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        target = slots[2]["start"]
        await self._book(appt_type, target.hour)

        member, _ = await appt_type.resolve_booking_slot(target)
        self.assertIsNone(member, "a taken slot must not resolve a second time")

    async def test_it_accepts_an_iso_string(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        member, _ = await appt_type.resolve_booking_slot(slots[0]["start"].isoformat())
        self.assertIsNotNone(member)

    async def test_requesting_a_specific_staff_member_honours_it(self):
        second = (await self.User.create(
            name="Requested", email="requested@example.com",
            state="Activated", active=True,
            work_schedule=self.schedule.id, default_company=self.company.id,
        ))[0]
        appt_type = await self._type(staff=[["link", [self.staff.id, second.id]]])
        slots = await self._slots(appt_type)
        member, _ = await appt_type.resolve_booking_slot(slots[0]["start"], staff=second)
        self.assertEqual(member.id, second.id)

    async def test_a_staff_member_who_is_busy_does_not_resolve(self):
        appt_type = await self._type()
        slots = await self._slots(appt_type)
        target = slots[1]["start"]
        await self._book(appt_type, target.hour)

        member, _ = await appt_type.resolve_booking_slot(target, staff=self.staff)
        self.assertIsNone(member)

    async def test_auto_assign_prefers_the_least_loaded_member(self):
        """Load balancing: the practitioner with fewer appointments gets the next
        booking, so work doesn't pile onto whoever sorts first."""
        busy = self.staff
        quiet = (await self.User.create(
            name="Quiet Practitioner", email="quiet@example.com",
            state="Activated", active=True,
            work_schedule=self.schedule.id, default_company=self.company.id,
        ))[0]
        appt_type = await self._type(staff=[["link", [busy.id, quiet.id]]])

        # Give the first member some load on an unrelated day.
        other_day = self.monday + timedelta(days=1)
        start = datetime.combine(other_day, datetime.min.time()) + timedelta(hours=10)
        for n in range(3):
            await self.Appointment.create(
                appointment_type=appt_type.id, staff=busy.id,
                customer=self.customer.id,
                customer_name=f"Load {n}", customer_email="load@example.com",
                start_time=start + timedelta(hours=n),
                end_time=start + timedelta(hours=n, minutes=59),
                state="Confirmed", company=self.company.id,
            )

        slots = await self._slots(appt_type)
        member, _ = await appt_type.resolve_booking_slot(slots[0]["start"])
        self.assertEqual(member.id, quiet.id)
