# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The demo's plan has something to order on whatever day the demo is built.

Forecasts read COMPLETE months only. When the demo's confirmed sales were dated on the
install day, a demo built on the 1st of a month put most of its demand in the open month,
the forecast saw almost nothing, and the planning screen said "Nothing to order" — while
the same demo built late in a month suggested orders for a third of its products.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory_planning -k test_demo_plan
"""

from fullfinity.engine.base import as_company, company_today, get_model
from fullfinity.engine.testing import TestCase


class TestDemoPlan(TestCase):
    async def _demo_warehouse(self):
        warehouse = await get_model("Warehouse").filter(identifier="demo_warehouse_main").first()
        self.assertIsNotNone(warehouse, "the demo's main warehouse is not loaded")
        return warehouse

    async def test_demo_sales_history_sits_in_complete_months(self):
        warehouse = await self._demo_warehouse()
        with as_company(warehouse.company_id):
            month_start = (await company_today()).replace(day=1)
        orders = await (
            get_model("SaleOrder")
            .filter(
                identifier__startswith="demo_",
                state__in=["Confirmed", "Done"],
                warehouse=warehouse.id,
            )
            .all()
        )
        complete = [o for o in orders if o.date < month_start]
        self.assertGreaterEqual(
            len(complete),
            len(orders) - 1,
            "the demo's confirmed orders must be dated in months that have already ended",
        )
        self.assertGreaterEqual(len({(o.date.year, o.date.month) for o in complete}), 4)

    async def test_demo_plan_suggests_orders(self):
        warehouse = await self._demo_warehouse()
        with as_company(warehouse.company_id):
            result = await get_model("PlanningRun").generate_now()
        self.assertTrue(result["has_data"], result.get("reason"))
        self.assertGreater(result["grid"]["needs_action_count"], 0)
