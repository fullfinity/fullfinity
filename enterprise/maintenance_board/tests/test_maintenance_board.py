# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Maintenance Board: the board is offered on the app's own action, and its arch fits the model.

The view itself is validated when it is saved (`resource_timeline_errors`); what can still
go wrong without a sound is the action — a board no action links is unreachable, and a
`modes` list that drops one of the app's own views hides it.

Run with:
    ./fullfinity-server -c config.yaml test --module maintenance_board
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.testing import TestCase


class TestBoard(TestCase):
    async def setUp(self):
        self.view = await get_model("UiView").filter(identifier="maintenance_request_board_view").first()
        self.action = await get_model("WindowAction").filter(identifier="maintenance_request_action").first()
        self.root = self.view.arch[0]

    async def test_the_app_action_offers_the_board_beside_its_own_views(self):
        modes = [m.strip() for m in (self.action.modes or "").split(",")]
        self.assertIn("ResourceTimeline", modes)
        await self.action.fetch_related("views")
        linked = {v.type for v in self.action.views}
        self.assertIn("ResourceTimeline", linked)
        # Every view type the app links stays reachable from the switcher.
        for view_type in linked:
            if view_type != "Search":
                self.assertIn(view_type, modes)

    async def test_the_board_is_on_the_right_model(self):
        self.assertEqual(self.view.type, "ResourceTimeline")
        self.assertEqual(self.view.model, "MaintenanceRequest")

    async def test_the_rows_are_the_maintenance_technicians(self):
        """`resource_filter` selects maintenance team members, and nobody else."""
        User = get_model("User")
        Team = get_model("MaintenanceTeam")
        users = await User.filter(Q(groups__identifier="core_internal")).limit(2).all()
        if len(users) < 2:
            self.skipTest("needs two internal users")
        tech, other = users[0], users[1]
        await Team.create(name="Board Test Crew", members=[["link", [tech.id]]])
        rows = {u.id for u in await User.filter(eval_q(self.root["resource_filter"])).all()}
        self.assertIn(tech.id, rows)
        if not await Team.filter(Q(members__id=other.id)).first():
            self.assertNotIn(other.id, rows)
