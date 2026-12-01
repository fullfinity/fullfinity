# SPDX-License-Identifier: Apache-2.0
"""A Route action opens without views.

A `Route` action leaves the app shell for its own path (the shop-floor and barcode kiosks),
so it carries no views — exactly like a `Client` action. `get_action` exempted only
`Client` from its "an action must have views" guard, so every Route menu raised
"Unable to locate view(s) for the requested action" the moment it was clicked.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k RouteActionOpens
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import get_model


class TestRouteActionOpens(TestCase):
    async def test_a_route_action_builds_and_names_its_route(self):
        from fullfinity.engine.action_builder import get_action

        registry_row = await get_model("ModelRegistry").filter(model="Company").first()
        action = (await get_model("WindowAction").create(
            name="Route Probe Action",
            identifier="route_probe_action",
            module="core",
            model=registry_row.id,
            type="Route",
            route="/app/route-probe",
        ))[0]

        payload = await get_action(action_id=action.id)

        self.assertEqual(
            payload["route"],
            "/app/route-probe",
            "a Route action has no views — building it must hand the shell its route, "
            "not refuse for lack of views",
        )
