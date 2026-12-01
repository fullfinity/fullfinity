# SPDX-License-Identifier: Apache-2.0
"""Non-working time, per person, in the instant it really is.

`WorkSchedule.nonworking_bands` speaks the schedule's own clock: "08:00–16:00" is 08:00
where the schedule runs. The Calendar read those bands as UTC, so a Dubai team's working day
was shaded as if it began at noon. Both the Calendar (`calendar_nonworking`, the viewer) and a
resource board (`board_unavailability`, every row) now go through `User.nonworking_utc`, which
converts through the schedule's timezone — one answer for both screens.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k board_unavailability
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

MON = date(2026, 6, 22)
TUE = date(2026, 6, 23)


class TestBoardUnavailability(TestCase):
    async def _schedule(self, zone):
        WorkSchedule = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        company = await get_model("Company").filter().first()
        schedule = await WorkSchedule.create(name=f"Board 8-16 {zone}", company=company, timezone=zone)
        await WSL.create(schedule=schedule.id, day_of_week="Monday", start_time=8.0, end_time=16.0)
        return schedule

    async def test_a_schedule_in_another_zone_is_shaded_at_its_real_instant(self):
        """08:00–16:00 in Dubai (UTC+4) is 04:00–12:00 UTC."""
        admin = await self.ensure_admin_user()
        await admin.update(work_schedule=(await self._schedule("Asia/Dubai")).id)
        self.act_as(admin)
        bands = await get_model("User").calendar_nonworking(date_from=MON.isoformat(), date_to=TUE.isoformat())
        self.assertEqual(
            bands,
            [
                ["2026-06-21T20:00:00", "2026-06-22T04:00:00"],
                ["2026-06-22T12:00:00", "2026-06-22T20:00:00"],
            ],
        )

    async def test_the_board_gives_every_row_its_own_time(self):
        """Two people on different schedules each get their own bands, keyed by id."""
        User = get_model("User")
        admin = await self.ensure_admin_user()
        await admin.update(work_schedule=(await self._schedule("UTC")).id)
        other = await User.filter(id__neq=admin.id).first()
        if other is None:
            self.skipTest("needs a second user")
        await other.update(work_schedule=None)

        rows = await User.board_unavailability(
            resource_ids=[admin.id, other.id], date_from=MON.isoformat(), date_to=TUE.isoformat()
        )
        self.assertEqual(
            rows[str(admin.id)],
            [["2026-06-22T00:00:00", "2026-06-22T08:00:00"], ["2026-06-22T16:00:00", "2026-06-23T00:00:00"]],
        )
        # No schedule → nothing shaded (never a guess, never an error).
        self.assertEqual(rows[str(other.id)], [])

    async def test_the_board_and_the_calendar_agree(self):
        """The viewer's own row on a board is exactly their Calendar shading."""
        User = get_model("User")
        admin = await self.ensure_admin_user()
        await admin.update(work_schedule=(await self._schedule("Europe/London")).id)
        self.act_as(admin)
        mine = await User.calendar_nonworking(date_from=MON.isoformat(), date_to=TUE.isoformat())
        row = (await User.board_unavailability(
            resource_ids=[admin.id], date_from=MON.isoformat(), date_to=TUE.isoformat()
        ))[str(admin.id)]
        self.assertEqual(mine, row)
