"""Multi-level BOM explosion in the planning run (dependent demand).

A manufactured / kit product's planned production must cascade into demand for
its components, level by level, so a forecast on a finished good drives orders
for its sub-assemblies and raw materials.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory_planning -k "test_bom_explosion"
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestBomExplosion(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")

        self.company = await Company.create(name="BOM Co")
        self.warehouse = await Warehouse.create(name="BOM WH", code="BOMW", company=self.company)
        await self.warehouse.fetch_related("location_stock")

        self.fg = await self._variant("Finished Good")
        self.sub = await self._variant("Sub Assembly")
        self.raw = await self._variant("Raw Material")

        # FG = 2 x SUB ; SUB = 3 x RAW  (so 1 FG -> 6 RAW through two levels)
        fg_bom = await Bom.create(product=self.fg.product, quantity=1, type="Kit")
        await BomLine.create(bom=fg_bom, component_variant=self.sub, quantity=2)
        sub_bom = await Bom.create(product=self.sub.product, quantity=1, type="Kit")
        await BomLine.create(bom=sub_bom, component_variant=self.raw, quantity=3)

    async def _variant(self, name):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        product = await Product.create(name=name, product_type="Storable", tracking="None")
        return await ProductVariant.filter(product=product).first()

    async def _run(self):
        PlanningRun = get_model("PlanningRun")
        run = await PlanningRun.create(
            name="BOM Run",
            run_date=date(2026, 6, 1),
            bucket="Month",
            horizon_periods=3,
            warehouse=self.warehouse,
            company=self.company,
        )
        await run.action_compute()
        return run

    async def _line(self, run, variant, bucket_date):
        SupplyPlanLine = get_model("SupplyPlanLine")
        return await SupplyPlanLine.filter(
            run=run.id,
            product_variant=variant.id,
            bucket_date=bucket_date,
        ).first()

    async def test_demand_cascades_through_two_bom_levels(self):
        DemandForecast = get_model("DemandForecast")
        # 10 units of finished-good demand in July; nothing on hand anywhere.
        await DemandForecast.create(
            product_variant=self.fg,
            warehouse=self.warehouse,
            bucket="Month",
            period_start=date(2026, 7, 1),
            period_end=date(2026, 8, 1),
            quantity=10,
            forecast_type="Manual",
            company=self.company,
        )
        run = await self._run()
        july = date(2026, 7, 1)

        fg = await self._line(run, self.fg, july)
        sub = await self._line(run, self.sub, july)
        raw = await self._line(run, self.raw, july)

        # Finished good: forecast 10 -> suggest 10.
        self.assertAlmostEqual(fg.forecast_demand, 10.0)
        self.assertAlmostEqual(fg.suggested_qty, 10.0)

        # Sub-assembly: 2 per FG -> dependent demand 20 -> suggest 20.
        self.assertIsNotNone(sub)
        self.assertAlmostEqual(sub.dependent_demand, 20.0)
        self.assertAlmostEqual(sub.forecast_demand, 0.0)
        self.assertAlmostEqual(sub.suggested_qty, 20.0)

        # Raw material: 3 per SUB -> dependent demand 60 -> suggest 60.
        self.assertIsNotNone(raw)
        self.assertAlmostEqual(raw.dependent_demand, 60.0)
        self.assertAlmostEqual(raw.suggested_qty, 60.0)

    async def test_on_hand_subassembly_reduces_downstream_demand(self):
        DemandForecast = get_model("DemandForecast")
        StockLevel = get_model("StockLevel")
        # 5 SUB already on hand at the stock location.
        await StockLevel.create(
            product_variant=self.sub,
            location=self.warehouse.location_stock,
            quantity=5,
        )
        await DemandForecast.create(
            product_variant=self.fg,
            warehouse=self.warehouse,
            bucket="Month",
            period_start=date(2026, 7, 1),
            period_end=date(2026, 8, 1),
            quantity=10,
            forecast_type="Manual",
            company=self.company,
        )
        run = await self._run()
        july = date(2026, 7, 1)

        sub = await self._line(run, self.sub, july)
        raw = await self._line(run, self.raw, july)
        # SUB dependent 20, but 5 on hand -> make only 15.
        self.assertAlmostEqual(sub.dependent_demand, 20.0)
        self.assertAlmostEqual(sub.suggested_qty, 15.0)
        # RAW demand follows the 15 SUB actually made -> 45, not 60.
        self.assertAlmostEqual(raw.dependent_demand, 45.0)
        self.assertAlmostEqual(raw.suggested_qty, 45.0)

    async def test_pegging_traces_dependent_demand_to_parents(self):
        DemandForecast = get_model("DemandForecast")
        SupplyPlanPeg = get_model("SupplyPlanPeg")
        await DemandForecast.create(
            product_variant=self.fg,
            warehouse=self.warehouse,
            bucket="Month",
            period_start=date(2026, 7, 1),
            period_end=date(2026, 8, 1),
            quantity=10,
            forecast_type="Manual",
            company=self.company,
        )
        run = await self._run()
        july = date(2026, 7, 1)

        # SUB's dependent demand (20) is pegged to FG.
        sub_pegs = await SupplyPlanPeg.peg_detail(run.id, self.sub.id, self.warehouse.id, july)
        self.assertEqual(len(sub_pegs), 1)
        self.assertEqual(sub_pegs[0]["parent_variant_id"], self.fg.id)
        self.assertAlmostEqual(sub_pegs[0]["quantity"], 20.0)

        # RAW's dependent demand (60) is pegged to SUB.
        raw_pegs = await SupplyPlanPeg.peg_detail(run.id, self.raw.id, self.warehouse.id, july)
        self.assertEqual(len(raw_pegs), 1)
        self.assertEqual(raw_pegs[0]["parent_variant_id"], self.sub.id)
        self.assertAlmostEqual(raw_pegs[0]["quantity"], 60.0)

        # The full tree from RAW walks up: RAW <- SUB (60) <- FG (20).
        tree = await SupplyPlanPeg.peg_tree(run.id, self.raw.id, self.warehouse.id, july)
        self.assertEqual(len(tree), 1)
        self.assertEqual(tree[0]["parent_variant_id"], self.sub.id)
        self.assertAlmostEqual(tree[0]["quantity"], 60.0)
        self.assertEqual(len(tree[0]["children"]), 1)
        self.assertEqual(tree[0]["children"][0]["parent_variant_id"], self.fg.id)
        self.assertAlmostEqual(tree[0]["children"][0]["quantity"], 20.0)

    async def test_no_bom_means_no_explosion(self):
        # A plain product with a reorder rule and no BOM nets flat (no components).
        ReplenishmentRule = get_model("ReplenishmentRule")
        plain = await self._variant("Plain Widget")
        await ReplenishmentRule.create(
            product_variant=plain,
            location=self.warehouse.location_stock,
            warehouse=self.warehouse,
            minimum_qty=5,
            maximum_qty=5,
            quantity_multiple=1,
        )
        run = await self._run()
        SupplyPlanLine = get_model("SupplyPlanLine")
        lines = await SupplyPlanLine.filter(run=run.id, product_variant=plain.id).all()
        self.assertTrue(all((l.dependent_demand or 0) == 0 for l in lines))
