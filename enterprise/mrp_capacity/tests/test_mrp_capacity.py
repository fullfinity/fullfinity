"""
mrp_capacity tests — the rough-cut capacity check on the planning confirm seam.

Risk #2: the capacity check must stay inert when the feature gate is off and must
only ever warn (never block). The load board is a TimelineHeatmap fed by the
computed WorkCenterLoad.ui_load data_method (lists every work center with load %
+ overload); its shape and self-positional invocation are covered here too.

Run with:
    ./fullfinity-server -c config.yaml -db fullfinity test --module mrp_capacity
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param


class TestMrpCapacity(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        BomOperation = get_model("BomOperation")
        WorkCenter = get_model("WorkCenter")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        Currency = get_model("Currency")

        self.currency = await Currency.filter(name="USD").first()
        if not self.currency:
            self.currency = await Currency.create(name="USD", symbol="$", rounding=0.01)
        self.company = await Company.create(name="CAP Co", currency=self.currency)
        self.warehouse = await Warehouse.create(name="CAP WH", code="CAP-WH", company=self.company)

        self.finished = await Product.create(name="CAP Finished", track_inventory=True, company=self.company)
        self.finished_v = await ProductVariant.filter(product=self.finished, active=True).first()
        self.component = await Product.create(name="CAP Component", track_inventory=True, company=self.company)
        self.component_v = await ProductVariant.filter(product=self.component, active=True).first()

        # 1 working hour/day → 60 available minutes/day (no schedule = fallback hours).
        self.work_center = await WorkCenter.create(
            name="CAP Station", capacity=1.0, cost_per_hour=50.0, time_efficiency=100.0,
            hours_per_day=1.0, company=self.company, currency=self.currency,
        )

        self.bom = await Bom.create(product=self.finished, quantity=1.0, type="Normal")
        self.bom = self.bom[0]
        await BomLine.create(bom=self.bom, component_variant=self.component_v, quantity=1.0, sequence=10)
        self.operation = await BomOperation.create(
            bom=self.bom, name="Assemble", sequence=10, work_center=self.work_center,
            setup_time=0.0, duration_per_unit=10.0, cleanup_time=0.0,
        )
        self.operation = self.operation[0]

    async def test_rough_cut_warns_when_overloaded(self):
        await set_param("mrp_use_capacity_planning", "true")
        run, line = await self._planning_line(quantity=1000.0)  # 10 min/unit → 10000 min ≫ 30×60
        warnings = await run.before_confirm([line])
        self.assertTrue(warnings)
        self.assertTrue(any("CAP Station" in w for w in warnings))

    async def test_rough_cut_inert_when_disabled(self):
        await set_param("mrp_use_capacity_planning", "false")
        run, line = await self._planning_line(quantity=1000.0)
        warnings = await run.before_confirm([line])
        self.assertEqual(warnings, [])

    async def test_rough_cut_no_warning_within_capacity(self):
        await set_param("mrp_use_capacity_planning", "true")
        run, line = await self._planning_line(quantity=1.0)  # 10 min ≪ available
        warnings = await run.before_confirm([line])
        self.assertEqual(warnings, [])

    async def test_ui_load_shape_and_self_invocation(self):
        # The Capacity Load board calls WorkCenterLoad.ui_load via /api/execute,
        # which instantiates an in-memory record and invokes method(instance, ...).
        # Mirror that exactly (self-positional) so the contract stays honest.
        WorkCenterLoad = get_model("WorkCenterLoad")
        instance = await WorkCenterLoad.new({})
        result = await WorkCenterLoad.ui_load(instance, bucket="Day", anchor=date.today().isoformat())

        self.assertIn("buckets", result)
        self.assertIn("rows", result)
        self.assertEqual(len(result["buckets"]), 14)  # Day granularity → 14 buckets

        # Every ACTIVE work center is a row — including idle ones (the whole point
        # of the computed source: a record query can't surface idle resources).
        row = next((r for r in result["rows"] if r["label"] == "CAP Station"), None)
        self.assertIsNotNone(row)
        self.assertEqual(len(row["cells"]), 14)
        # No work orders scheduled → idle across the board, each cell render-ready.
        self.assertTrue(all(c["level"] == "idle" for c in row["cells"]))
        self.assertTrue(all(set(c) == {"value", "display", "tooltip", "level"} for c in row["cells"]))

    async def test_ui_load_bucket_counts_and_bad_anchor(self):
        WorkCenterLoad = get_model("WorkCenterLoad")
        instance = await WorkCenterLoad.new({})
        week = await WorkCenterLoad.ui_load(instance, bucket="Week", anchor=None)
        month = await WorkCenterLoad.ui_load(instance, bucket="Month", anchor="not-a-date")
        self.assertEqual(len(week["buckets"]), 8)
        self.assertEqual(len(month["buckets"]), 6)  # bad anchor falls back to today, no crash

    async def _planning_line(self, quantity):
        PlanningRun = get_model("PlanningRun")
        SupplyPlanLine = get_model("SupplyPlanLine")
        run = (await PlanningRun.create(name="CAP Run", warehouse=self.warehouse))[0]
        line = (await SupplyPlanLine.create(
            run=run, product_variant=self.finished_v, warehouse=self.warehouse,
            suggested_qty=quantity, suggested_action="Manufacture",
        ))[0]
        return run, line


class TestManufactureNetting(TestCase):
    """The supply plan must map a Manufacture supply route to a Manufacture action.

    This case needs BOTH the inventory_planning netting engine AND the mrp-owned
    "Manufacture" route action (added to RouteStep.action via `_selection_add`).
    mrp_capacity is the bridge whose dependency closure includes both, so the test
    lives here rather than in either single-module suite (mrp doesn't know netting;
    inventory_planning doesn't register "Manufacture").
    """

    async def setUp(self):
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.company = await Company.create(name="MfgNet Co")
        self.warehouse = await Warehouse.create(name="MfgNet WH", code="MFGN", company=self.company)
        self.product = await Product.create(name="Made Thing", product_type="Storable", tracking="None")
        self.variant = await ProductVariant.filter(product=self.product).first()

    async def test_supply_route_sets_manufacture_action(self):
        # A product with a Manufacture Supply route and no replenishment rule
        # should suggest Manufacture, not the hardcoded Buy default.
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")
        DemandForecast = get_model("DemandForecast")
        PlanningRun = get_model("PlanningRun")
        SupplyPlanLine = get_model("SupplyPlanLine")

        route = await Route.create(name="Make Route", route_type="Supply", active=True, sequence=1)
        await RouteStep.create(route=route, action="Manufacture", sequence=1)
        await self.product.update(routes=[["L", route.id]])

        await DemandForecast.create(
            product_variant=self.variant,
            warehouse=self.warehouse,
            bucket="Month",
            period_start=date(2026, 7, 1),
            period_end=date(2026, 8, 1),
            quantity=10,
            forecast_type="Manual",
            company=self.company,
        )

        run = (await PlanningRun.create(
            name="MfgNet Run",
            run_date=date(2026, 6, 1),
            horizon_periods=3,
            bucket="Month",
            warehouse=self.warehouse,
            company=self.company,
        ))[0]
        await run.action_compute()

        line = (
            await SupplyPlanLine.filter(run=run.id, product_variant=self.variant.id)
            .order_by("suggested_qty DESC")
            .first()
        )
        self.assertGreater(line.suggested_qty, 0)
        self.assertEqual(line.suggested_action, "Manufacture")
