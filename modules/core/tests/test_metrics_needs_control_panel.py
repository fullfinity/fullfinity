# SPDX-License-Identifier: Apache-2.0
"""/api/metrics (host CPU, memory and disk use) answered anyone; it is the Control Panel's gauge
and sits behind the Control Panel login like the rest of that screen.

Run: ./fullfinity-server -c config.yaml test --module core -k metrics_needs_control_panel
"""
from fastapi.routing import APIRoute

from fullfinity.engine.api import api
from fullfinity.engine.control_panel_key import requires_control_panel
from fullfinity.engine.testing import TestCase


class TestMetricsNeedsControlPanel(TestCase):
    async def test_the_route_is_guarded(self):
        route = next(r for r in api.router.routes if isinstance(r, APIRoute) and r.path == "/api/metrics")
        guards = [d.call for d in route.dependant.dependencies]
        self.assertIn(requires_control_panel, guards)
