# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""timesheet_advanced — the enterprise weekly TimeGrid over the shared Timesheet.

A view-only add-on (no new models), so the test just asserts the grid view + action
compose with the expected TimeGrid arch. Enterprise gating is licensed in test mode.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestTimesheetGridView(TestCase):
    async def test_grid_view_composes(self):
        UiView = get_model("UiView")
        view = await UiView.filter(identifier="timesheet_grid_view").first()
        self.assertIsNotNone(view, "timesheet_grid_view should be installed")
        self.assertEqual(view.type, "TimeGrid")
        self.assertEqual(view.model, "Timesheet")

        # The TimeGrid arch declares the three axes the component reads.
        arch = view.arch[0]
        self.assertEqual(arch["row"]["field"], "task")
        self.assertEqual(arch["period"]["field"], "date")
        self.assertEqual(arch["period"]["bucket"], "day")
        self.assertEqual(arch["measure"]["field"], "hours")

    async def test_grid_action_and_menu(self):
        WindowAction = get_model("WindowAction")
        action = await WindowAction.filter(identifier="timesheet_grid_action").first()
        self.assertIsNotNone(action)
        self.assertIn("TimeGrid", action.modes)

        UiMenu = get_model("UiMenu")
        menu = await UiMenu.filter(identifier="timesheet_grid_menu").first()
        self.assertIsNotNone(menu)
