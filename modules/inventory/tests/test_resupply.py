# SPDX-License-Identifier: Apache-2.0
"""Resupply from another warehouse.

Configured on the warehouse (`resupply_from`), expressed as a route — the same shape as
reception and delivery, which are also warehouse presets that generate system routes.
The step's `Transfer` action is the demand-driven counterpart of ReplenishmentRule's
"Transfer" method: that resupplies on stock level, this one on a customer's order.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k resupply
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestResupplyRouteGeneration(TestCase):
    async def setUp(self):
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        self.company = await Company.create(name="Resupply Co")
        self.main = await Warehouse.create(name="Resupply Main", code="RMAIN", company=self.company)
        self.source = await Warehouse.create(name="Resupply Source", code="RSRC", company=self.company)

    async def test_ticking_a_warehouse_generates_its_route(self):
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")

        await self.main.update(resupply_from=[["link", [self.source.id]]])
        await self.main._create_resupply_routes(Route, RouteStep, None)

        route = await Route.filter(code=f"{self.main.code}-RESUPPLY-{self.source.code}").first()
        self.assertIsNotNone(route, "ticking a warehouse must generate its resupply route")
        self.assertEqual(route.route_type, "Supply")
        self.assertTrue(route.is_system)

        steps = await RouteStep.filter(route=route.id).prefetch_related(
            "source_location", "dest_location"
        ).all()
        self.assertEqual(len(steps), 1)
        await self.source.fetch_related("location_stock")
        await self.main.fetch_related("location_stock")
        self.assertEqual(steps[0].action, "Transfer")
        self.assertEqual(steps[0].source_location.id, self.source.location_stock.id)
        self.assertEqual(steps[0].dest_location.id, self.main.location_stock.id)

    async def test_unticking_removes_the_route(self):
        """Regenerated wholesale, so a stale route cannot keep resolving."""
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")

        await self.main.update(resupply_from=[["link", [self.source.id]]])
        await self.main._create_resupply_routes(Route, RouteStep, None)
        code = f"{self.main.code}-RESUPPLY-{self.source.code}"
        self.assertIsNotNone(await Route.filter(code=code).first())

        await self.main.update(resupply_from=[["set", []]])
        await self.main._create_resupply_routes(Route, RouteStep, None)
        self.assertIsNone(
            await Route.filter(code=code).first(),
            "unticking must remove the route, not leave one that still resolves",
        )

    async def test_editing_the_list_on_the_warehouse_updates_its_routes(self):
        """The form writes `resupply_from` and nothing else, so that write alone must add the
        route for a newly named warehouse and remove the one for a warehouse taken off."""
        Route = get_model("Route")
        code = f"{self.main.code}-RESUPPLY-{self.source.code}"

        await self.main.update(resupply_from=[["link", [self.source.id]]])
        self.assertIsNotNone(await Route.filter(code=code).first())

        await self.main.update(resupply_from=[["set", []]])
        self.assertIsNone(await Route.filter(code=code).first())

    async def test_a_warehouse_cannot_resupply_itself(self):
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")

        await self.main.update(resupply_from=[["link", [self.main.id]]])
        await self.main._create_resupply_routes(Route, RouteStep, None)
        self.assertIsNone(
            await Route.filter(code=f"{self.main.code}-RESUPPLY-{self.main.code}").first()
        )


class TestChosenWarehouseRoutesAreKept(TestCase):
    """A warehouse's reception, delivery and internal routes start as the routes built from
    its steps. Choosing another route replaces them, and changing the steps afterwards must
    keep the choice while still rebuilding the generated route."""

    async def setUp(self):
        Company = get_model("Company")
        self.company = await Company.create(name="Chosen Route Co")
        self.warehouse = await get_model("Warehouse").create(
            name="Chosen Route WH", code="CRWH", company=self.company,
        )

    async def test_generated_routes_are_linked_on_create(self):
        await self.warehouse.fetch_related("reception_route", "delivery_route", "internal_route")
        self.assertEqual(self.warehouse.reception_route.code, "CRWH-RECV")
        self.assertEqual(self.warehouse.delivery_route.code, "CRWH-DELV")
        self.assertEqual(self.warehouse.internal_route.code, "CRWH-INT")

    async def test_a_chosen_route_survives_a_change_of_steps(self):
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")
        own = await Route.create(name="Our Own Reception", route_type="Reception")
        await self.warehouse.update(reception_route=own)

        await self.warehouse.update(reception_steps="Two-Step")

        fresh = await get_model("Warehouse").filter(id=self.warehouse.id).first()
        self.assertEqual(fresh.reception_route_id, own.id, "changing steps replaced the chosen route")
        generated = await Route.filter(code="CRWH-RECV").first()
        self.assertEqual(
            await RouteStep.filter(route=generated.id).count(), 2,
            "the generated route must still follow the new steps",
        )

    async def test_the_generated_route_follows_a_change_of_steps(self):
        await self.warehouse.update(delivery_steps="Two-Step")
        fresh = await get_model("Warehouse").filter(id=self.warehouse.id).prefetch_related(
            "delivery_route"
        ).first()
        self.assertEqual(fresh.delivery_route.code, "CRWH-DELV")
