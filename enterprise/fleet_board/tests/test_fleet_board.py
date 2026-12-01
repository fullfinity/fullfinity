# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Fleet board: a vehicle's custody on one row per vehicle, the driver still holding it open-ended.

The board is the only standalone door to assignments, so its action must resolve its own
views, and the window it reads must include the custody that is still running — an
assignment with no end date is the CURRENT driver, and a date filter on `end_date >= …`
alone would hide exactly that one.

Run with:
    ./fullfinity-server -c config.yaml test --module fleet_board
"""

from datetime import date, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.testing import TestCase


class TestFleetBoard(TestCase):
    async def setUp(self):
        self.view = await get_model("UiView").filter(identifier="fleet_assignment_board_view").first()
        self.action = await get_model("WindowAction").filter(identifier="fleet_assignment_action").first()
        self.root = self.view.arch[0]

    async def test_the_action_opens_on_the_board_and_links_all_its_views(self):
        modes = [m.strip() for m in (self.action.modes or "").split(",")]
        self.assertEqual(modes[0], "ResourceTimeline")
        await self.action.fetch_related("views")
        self.assertEqual({v.type for v in self.action.views}, {"ResourceTimeline", "List", "Form"})

    async def test_an_open_custody_is_inside_the_window_the_board_reads(self):
        """The same window the client asks for (useCalendarData.windowFilter, open-ended)."""
        Equipment = get_model("Equipment")
        Contact = get_model("Contact")
        Assignment = get_model("VehicleAssignment")
        van = (await Equipment.create(name="Board Test Van", is_vehicle=True))[0]
        driver = (await Contact.create(name="Board Test Driver", entity_type="Person"))[0]
        since = date.today() - timedelta(days=60)
        held = (await Assignment.create(vehicle=van.id, driver=driver.id, start_date=since))[0]

        start, end = date.today().replace(day=1), date.today() + timedelta(days=31)
        window = eval_q(
            f"Q(start_date__lte='{end}') & (Q(end_date__gte='{start}') | Q(end_date=None))"
        )
        found = await Assignment.filter(window & Q(vehicle=van.id)).all()
        self.assertEqual([a.id for a in found], [held.id])

        # …and the vehicle has a row on the board.
        rows = await Equipment.filter(eval_q(self.root["resource_filter"]) & Q(id=van.id)).all()
        self.assertEqual(len(rows), 1)
