# SPDX-License-Identifier: Apache-2.0
"""The server and the client name the same kinds of chart, and both renderers draw them all.

There used to be three lists: the Chart view drew donut/area/bar/radar, the dashboard widget
also drew `line`, the server accepted any text, and a kind a renderer did not know fell
back to a bar chart without a word. Now the server's `CHART_TYPES` is the one list: views
are checked against it on save, and this test pins the client's copy
(`app/src/components/Chart/chartTypes.js`) and both renderers' branches to it.

Run: ./fullfinity-server -c config.yaml test --module core -k test_chart_types_agree
"""

import re
from pathlib import Path

from fullfinity.engine.base import UserError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_prop_schema import (
    CHART_TYPES,
    VALUE_AXIS_CHART_TYPES,
    validate_node_types,
    validate_properties,
)

APP = Path(__file__).resolve().parents[4] / "app" / "src" / "components"


def _cases(path: Path) -> set:
    return set(re.findall(r'case\s+["\'](\w+)["\']\s*:', path.read_text()))


class ChartTypesAgreeTest(TestCase):
    async def test_the_client_list_is_the_server_list(self):
        source = (APP / "Chart" / "chartTypes.js").read_text()
        client = tuple(re.findall(r"value:\s*'(\w+)'", source))
        self.assertEqual(client, CHART_TYPES)

    async def test_the_chart_view_draws_every_kind(self):
        missing = set(CHART_TYPES) - _cases(APP / "Chart" / "Chart.jsx")
        self.assertEqual(missing, set(), "the Chart view has no branch for these kinds")

    async def test_the_dashboard_widget_draws_every_kind(self):
        missing = set(CHART_TYPES) - _cases(APP / "Dashboard" / "widgets" / "ChartWidget.jsx")
        self.assertEqual(missing, set(), "the dashboard chart widget has no branch for these kinds")

    async def test_an_unknown_kind_is_refused_on_a_widget(self):
        with self.assertRaises(UserError):
            validate_properties({"chartType": "pie"}, element_type="widget")
        validate_properties({"chartType": "line"}, element_type="widget")

    async def test_an_unknown_kind_is_refused_on_a_chart_view(self):
        with self.assertRaises(UserError):
            validate_node_types({"chart_type": "pie"}, identifier="t", view_type="Chart")
        validate_node_types({"chart_type": "donut"}, identifier="t", view_type="Chart")

    async def test_the_value_axis_kinds_agree(self):
        source = (APP / "Chart" / "chartTypes.js").read_text()
        client = tuple(re.findall(r"value:\s*'(\w+)'[^}]*valueAxis:\s*true", source))
        self.assertEqual(client, VALUE_AXIS_CHART_TYPES)


class ChartWidgetMarksTest(TestCase):
    """A dashboard chart's target, bands and row limit are refused where they would not draw."""

    def _dashboard(self, **props):
        return [{"type": "widget", "widget": "Chart", "properties": {"title": "T", **props}}]

    def _refused(self, **props):
        with self.assertRaises(UserError):
            validate_node_types(self._dashboard(**props), identifier="t", view_type="Dashboard")

    def _accepted(self, **props):
        validate_node_types(self._dashboard(**props), identifier="t", view_type="Dashboard")

    async def test_a_target_and_bands_draw_on_a_value_axis(self):
        self._accepted(chartType="line", target=5000, bands=[{"from": 0, "to": 3000, "label": "Behind", "color": "red"}])
        # No chartType means a bar chart.
        self._accepted(target=10)

    async def test_a_target_on_a_chart_without_an_axis_is_refused(self):
        self._refused(chartType="donut", target=10)
        self._refused(chartType="ranking", bands=[{"from": 0, "to": 1}])

    async def test_a_malformed_band_is_refused(self):
        self._refused(bands=[{"from": 0}])
        self._refused(bands=[{"from": "0", "to": 5}])
        self._refused(bands=[{"from": True, "to": 5}])
        self._refused(bands=[{"from": 0, "to": 5, "colour": "red"}])
        self._refused(bands={"from": 0, "to": 5})

    async def test_a_target_setting_follows_the_target_rules(self):
        self._accepted(chartType="bar", targetSetting="sale_monthly_target")
        self._refused(chartType="donut", targetSetting="sale_monthly_target")
        self._refused(chartType="bar", target=5, targetSetting="sale_monthly_target")

    async def test_a_limit_belongs_to_a_ranking(self):
        self._accepted(chartType="ranking", limit=5)
        self._refused(chartType="bar", limit=5)
