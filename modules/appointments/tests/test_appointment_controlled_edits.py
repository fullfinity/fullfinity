# SPDX-License-Identifier: Apache-2.0
"""The freeze on a closed appointment (`Appointment._controlled_edits`).

Run as a REAL appointments role — the harness's ambient elevate() bypasses the freeze — so
the check fires as it does on the form. Both halves: moving or rewriting a delivered, missed
or cancelled appointment is refused, and every workflow step that writes on one (marking a
no-show, cancelling with its meeting, confirming a cancelled booking again) still goes
through.
"""

from datetime import timedelta

from fullfinity.engine.base import UserError

from fullfinity.modules.appointments.tests.test_appointment_booking import BookingTestBase

ROLE = "appointments_manager_group"


class TestClosedAppointmentControlledEdits(BookingTestBase):
    async def test_completed_appointment_is_frozen(self):
        appt_type = await self._type()
        appt = await self._appointment(appt_type)
        async with self.act_as_role(ROLE):
            type(self).env.active_company_ids = frozenset({self.company.id})
            await appt.action_mark_completed()
            appt = await self._reload(appt)
            with self.assertRaises(UserError):
                await self.Appointment.update([appt], customer_name="Someone Else")
            with self.assertRaises(UserError):
                await self.Appointment.update(
                    [appt], start_time=appt.start_time + timedelta(hours=1),
                    end_time=appt.end_time + timedelta(hours=1),
                )
            with self.assertRaises(UserError):
                await appt.delete()
            # Correcting the outcome is still a state move.
            await appt.action_mark_no_show()
        self.assertEqual((await self._reload(appt)).state, "No Show")

    async def test_cancel_and_confirm_again(self):
        appt_type = await self._type()
        appt = await self._appointment(appt_type, state="Draft")
        async with self.act_as_role(ROLE):
            type(self).env.active_company_ids = frozenset({self.company.id})
            await appt.action_confirm()
            appt = await self._reload(appt)
            self.assertIsNotNone(appt.meeting_id)
            # Cancelling drops the meeting after the state has already moved to Cancelled.
            await appt.action_cancel(reason="Customer unwell")
            appt = await self._reload(appt)
            self.assertEqual(appt.state, "Cancelled")
            self.assertIsNone(appt.meeting_id)
            with self.assertRaises(UserError):
                await self.Appointment.update([appt], customer_phone="+1 555 0100")
            # Confirming again clears the cancellation in the write that leaves Cancelled.
            await appt.action_confirm()
            appt = await self._reload(appt)
            self.assertEqual(appt.state, "Confirmed")
            self.assertFalse(appt.cancel_reason)
            self.assertIsNone(appt.cancelled_on)
            await self.Appointment.update([appt], customer_phone="+1 555 0100")
        self.assertEqual((await self._reload(appt)).customer_phone, "+1 555 0100")
