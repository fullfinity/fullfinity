# SPDX-License-Identifier: Apache-2.0
"""Approved time off is subtracted from a staff member's working time.

hr shades the calendar from the employment schedule and leaves ``_approved_time_off_ranges``
for whoever owns time off; this module fills it in. The behaviour had no test at all while
it lived inside hr — which is also how hr came to name ``TimeOffRequest`` directly, raising on
every calendar read for an HR install without this app. So this pins both halves: the leave
actually lands in the bands, and it lands on the two callers that clip differently.
"""

import uuid
from datetime import date, datetime

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

# 2024-01-01 is a Monday; 01-06/07 are the weekend.
MON = date(2024, 1, 1)
TUE = date(2024, 1, 2)
WED = date(2024, 1, 3)
THU = date(2024, 1, 4)
FRI = date(2024, 1, 5)


def _fully_covered(bands, start, end):
    """Is every moment of [start, end) inside some band?

    `calendar_nonworking` MERGES its bands, so a day off does not survive as its own
    interval — it fuses with the surrounding off-hours (Tue 16:00 → Thu 08:00). Coverage is
    what the shading actually means, and it still discriminates: without the leave,
    Wednesday's 08:00–16:00 is working time and the day is not covered.
    """
    spans = sorted((datetime.fromisoformat(s), datetime.fromisoformat(e)) for s, e in bands)
    reached = start
    for span_start, span_end in spans:
        if span_start > reached:
            break
        reached = max(reached, span_end)
        if reached >= end:
            return True
    return reached >= end


class TestCalendarLeaveBands(TestCase):
    async def _weekday_schedule(self):
        """Mon–Fri, 08:00–16:00."""
        WS = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
        return sched

    async def _staff_on_leave(self, leave_from, leave_to, state="Approved"):
        """A user with an Employee, a weekday schedule, and one leave over the given range."""
        admin = await self.ensure_admin_user()
        schedule = await self._weekday_schedule()
        employee = await get_model("Employee").create(
            name=f"Emp {uuid.uuid4().hex[:4]}", user=admin.id, work_schedule=schedule.id
        )
        ltype = await get_model("TimeOffType").create(name=f"Annual {uuid.uuid4().hex[:4]}")
        await get_model("TimeOffRequest").create(
            employee=employee.id, time_off_type=ltype.id,
            date_from=leave_from, date_to=leave_to, state=state,
        )
        return admin

    async def test_approved_leave_shades_the_calendar(self):
        """A Wednesday off is a full non-working day, on top of the schedule's off-hours.

        Asserted as a whole-day band rather than "something changed": the folding used to be
        a loop inside hr, and a hook that silently returned nothing would still leave the
        schedule bands in place and look like a pass.
        """
        admin = await self._staff_on_leave(WED, WED)
        self.act_as(admin)

        bands = await get_model("User").calendar_nonworking(
            date_from=MON.isoformat(), date_to=FRI.isoformat()
        )
        self.assertTrue(
            _fully_covered(bands, datetime(2024, 1, 3), datetime(2024, 1, 4)),
            f"Wednesday is not shaded as a full day off — the approved leave was not "
            f"subtracted. Bands: {bands}",
        )

    async def test_leave_that_is_not_approved_is_not_subtracted(self):
        """A request still awaiting approval is not time off yet."""
        admin = await self._staff_on_leave(WED, WED, state="Draft")
        self.act_as(admin)

        bands = await get_model("User").calendar_nonworking(
            date_from=MON.isoformat(), date_to=FRI.isoformat()
        )
        self.assertFalse(
            _fully_covered(bands, datetime(2024, 1, 3), datetime(2024, 1, 4)),
            f"an unapproved request was shaded as though it were granted. Bands: {bands}",
        )

    async def test_leave_is_subtracted_from_availability_too(self):
        """The booking/availability seam reads the same time off — a different caller with a
        different clip, which is why the hook hands back unclipped ranges."""
        admin = await self._staff_on_leave(TUE, THU)
        self.act_as(admin)

        bands = await get_model("User").unavailable_intervals(admin, TUE, THU)
        self.assertIn(
            [datetime(2024, 1, 2, 0, 0), datetime(2024, 1, 5, 0, 0)],
            bands,
            "an approved Tue–Thu leave left the staff member bookable",
        )
