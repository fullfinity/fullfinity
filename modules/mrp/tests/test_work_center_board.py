# SPDX-License-Identifier: Apache-2.0
"""A work centre's row on the resource board: closed hours plus recorded downtime.

A centre that is down is as unavailable as one that is closed, and a stop still open is
happening now — it runs to the end of the window, the same rule planning uses
(`downtime_bands`).

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k work_center_board
"""

from datetime import date, datetime

from fullfinity.engine.base import get_model
from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase

MON = date(2026, 6, 22)
TUE = date(2026, 6, 23)


class TestWorkCenterBoard(MRPTestBase):
    async def test_closed_hours_and_downtime_shade_the_row(self):
        WorkSchedule = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        WorkCenter = get_model("WorkCenter")
        schedule = await WorkSchedule.create(name="Board WC 8-16", timezone="UTC")
        await WSL.create(schedule=schedule.id, day_of_week="Monday", start_time=8.0, end_time=16.0)
        centre = (await WorkCenter.create(name="Board Press", capacity=1.0, schedule=schedule.id))[0]

        Reason = get_model("WorkCenterDowntimeReason")
        reason = await Reason.filter(name="Breakdown").first() or (await Reason.create(name="Breakdown"))[0]
        await get_model("WorkCenterDowntime").create(
            work_center=centre.id, reason=reason.id,
            date_start=datetime(2026, 6, 22, 10, 0), date_end=datetime(2026, 6, 22, 11, 30),
        )

        rows = await WorkCenter.board_unavailability(
            resource_ids=[centre.id], date_from=MON.isoformat(), date_to=TUE.isoformat()
        )
        self.assertEqual(
            rows[str(centre.id)],
            [
                ["2026-06-22T00:00:00", "2026-06-22T08:00:00"],
                ["2026-06-22T10:00:00", "2026-06-22T11:30:00"],
                ["2026-06-22T16:00:00", "2026-06-23T00:00:00"],
            ],
        )
