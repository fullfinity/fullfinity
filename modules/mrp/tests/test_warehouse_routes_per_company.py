# SPDX-License-Identifier: Apache-2.0
"""Two companies' warehouses may share a code, and each keeps its own routes.

A warehouse code is unique only within its company and defaults to the initials of its name,
so two companies' "Main" warehouses are both "M". The system routes are coded from it
(`M-RECV`, `M-MFG-IN`, …), and while a route's code was unique across the whole database
each lookup found routes by that code alone: setting up the second warehouse found the FIRST
company's routes and rebuilt their steps onto its own locations. From then on one
company's receipts and manufacturing orders walked the other's stock — refused at the
write as a cross-company reference, or, where nothing checked, silently moved.

It surfaced as an intermittent test failure: two companies named "Produce Value <hex>"
collided only when the hex started with the same character.
"""
import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class TestWarehouseRoutesPerCompany(TestCase):
    async def _warehouse(self, code):
        usd = await get_model("Currency").filter(name="USD").first()
        company = (await get_model("Company").create(
            name=f"Route Owner {uuid.uuid4().hex[:6]}", currency=usd.id))[0]
        with as_company(company.id):
            warehouse = (await get_model("Warehouse").create(
                name=f"Shared Code {code}", code=code, company=company.id))[0]
        return company, warehouse

    async def _assert_routes_are_its_own(self, company, warehouse):
        RouteStep = get_model("RouteStep")
        with as_company(company.id):
            warehouse = await get_model("Warehouse").filter(id=warehouse.id).get()
            routes = [
                await warehouse.get_manufacturing_route(),
                await warehouse.get_finished_goods_route(),
            ]
            await warehouse.fetch_related("reception_route", "delivery_route", "internal_route")
            routes += [warehouse.reception_route, warehouse.delivery_route, warehouse.internal_route]
            for route in routes:
                self.assertIsNotNone(route)
                self.assertEqual(route.warehouse_id, warehouse.id, f"{route.code} is another warehouse's")
                for step in await RouteStep.filter(route=route.id).all():
                    await step.fetch_related("source_location", "dest_location")
                    for location in (step.source_location, step.dest_location):
                        if location is not None and location.company_id is not None:
                            self.assertEqual(
                                location.company_id, company.id,
                                f"{route.code} step '{step.name}' walks another company's stock",
                            )
        return {route.id for route in routes}

    async def test_two_companies_with_the_same_warehouse_code_keep_their_own_routes(self):
        first_company, first = await self._warehouse("DUP")
        second_company, second = await self._warehouse("DUP")

        first_routes = await self._assert_routes_are_its_own(first_company, first)
        second_routes = await self._assert_routes_are_its_own(second_company, second)
        self.assertFalse(first_routes & second_routes, "the two warehouses share a route")

        # Setting up the second warehouse must not have rewritten the first one's routes.
        await self._assert_routes_are_its_own(first_company, first)
