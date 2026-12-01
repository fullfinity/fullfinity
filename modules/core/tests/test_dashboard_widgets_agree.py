# SPDX-License-Identifier: Apache-2.0
"""The server and the client name the same kinds of dashboard widget.

A dashboard `widget` node names its kind (`widget: Chart`). The client draws a kind it does
not know as an "Unknown widget" card, and nothing on the server knew the list — so a
misspelled kind shipped as a broken card. The server's DASHBOARD_WIDGETS is checked on save;
this test pins it to what the client actually draws: its WIDGET_COMPONENTS map, plus
Greeting, which the dashboard leaves to the app header. Also pins the Hierarchy widget's
style vocabulary.

Run: ./fullfinity-server -c config.yaml test --module core -k test_dashboard_widgets_agree
"""

import re
from pathlib import Path

from fullfinity.engine.base import UserError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_prop_schema import (
    DASHBOARD_WIDGETS,
    HIERARCHY_STYLES,
    validate_node_types,
    validate_properties,
)

DASHBOARD = Path(__file__).resolve().parents[4] / "app" / "src" / "components" / "Dashboard"


class DashboardWidgetsAgreeTest(TestCase):
    async def test_the_server_list_is_what_the_client_draws(self):
        grid = (DASHBOARD / "DashboardGrid.jsx").read_text()
        block = grid[grid.index("const WIDGET_COMPONENTS = {"):]
        block = block[: block.index("};")]
        drawn = set(re.findall(r"^\s*(\w+):", block, re.MULTILINE))
        self.assertIn('item.widget === "Greeting"', (DASHBOARD / "Dashboard.jsx").read_text())
        self.assertEqual(set(DASHBOARD_WIDGETS), drawn | {"Greeting"})

    async def test_an_unknown_kind_is_refused(self):
        arch = [{"type": "row", "content": [{"type": "column", "content": [{"type": "widget", "widget": "Goall"}]}]}]
        with self.assertRaises(UserError):
            validate_node_types(arch, identifier="t", view_type="Dashboard")

    async def test_the_hierarchy_styles_are_the_ones_the_widget_draws(self):
        widget = (DASHBOARD / "widgets" / "HierarchyWidget.jsx").read_text()
        for style in HIERARCHY_STYLES:
            self.assertIn(style, widget)
        with self.assertRaises(UserError):
            validate_properties({"hierarchyStyle": "pie"}, element_type="widget")
