"""Integration tests for the time-phased supply planning run.

Covers the netting maths (net requirement, lot-sizing, cumulative projected
on-hand), scheduled-receipt / actual-demand bucketing, the consume-forecast
rule, determinism, and confirm-to-orders via the reused replenishment helpers.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory_planning -k "test_planning_run"
"""

import uuid
from datetime import date, datetime

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class PlanningRunTestBase(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Location = get_model("Location")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        ReplenishmentRule = get_model("ReplenishmentRule")

        sfx = uuid.uuid4().hex[:6]
        self.company = await Company.create(name=f"Planning Co {sfx}")
        self.warehouse = await Warehouse.create(
            name=f"Planning WH {sfx}",
            code=f"P{sfx}",
            company=self.company,
        )
        await self.warehouse.fetch_related("location_stock")
        self.stock_location = self.warehouse.location_stock

        # A source location that holds stock for Transfer replenishment.
        self.source_location = await Location.create(
            name=f"Planning Source {sfx}",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name=f"Planning Customer {sfx}",
            location_type="Customer",
        )

        self.internal_type = await TransferType.create(
            name=f"Planning Internal {sfx}",
            code=f"I{sfx}",
            direction="Internal",
            move_type="Internal",
            warehouse=self.warehouse,
            default_source_location=self.source_location,
            default_dest_location=self.stock_location,
        )
        self.delivery_type = await TransferType.create(
            name=f"Planning Delivery {sfx}",
            code=f"O{sfx}",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
        )

        self.product = await Product.create(
            name="Planning Product",
            product_type="Storable",
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        # On-hand: 20 at the warehouse stock location, 500 at the source.
        await StockLevel.create(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=20,
        )
        await StockLevel.create(
            product_variant=self.variant,
            location=self.source_location,
            quantity=500,
        )

        self.rule = await ReplenishmentRule.create(
            product_variant=self.variant,
            location=self.stock_location,
            warehouse=self.warehouse,
            minimum_qty=10,
            maximum_qty=10,
            quantity_multiple=1,
            replenish_method="Transfer",
            source_location=self.source_location,
            lead_days=7,
        )

    async def _forecast(self, period_start, period_end, qty, forecast_type="Manual"):
        DemandForecast = get_model("DemandForecast")
        return await DemandForecast.create(
            product_variant=self.variant,
            warehouse=self.warehouse,
            bucket="Month",
            period_start=period_start,
            period_end=period_end,
            quantity=qty,
            statistical_qty=qty if forecast_type == "Statistical" else 0.0,
            forecast_type=forecast_type,
            company=self.company,
        )

    async def _pending_move(self, source, dest, qty, when):
        """Create a Draft transfer + line (counts as pending committed move)."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        ttype = self.internal_type if dest == self.stock_location else self.delivery_type
        transfer = await Transfer.create(
            transfer_type=ttype,
            warehouse=self.warehouse,
            source_location=source,
            dest_location=dest,
            scheduled_date=when,
        )
        await TransferLine.create(
            transfer=transfer,
            product_variant=self.variant,
            source_location=source,
            dest_location=dest,
            planned_qty=qty,
        )
        return transfer

    async def _make_run(self):
        PlanningRun = get_model("PlanningRun")
        return await PlanningRun.create(
            name="Run 1",
            run_date=date(2026, 6, 1),
            horizon_periods=3,
            bucket="Month",
            warehouse=self.warehouse,
            company=self.company,
        )

    async def _lines_by_bucket(self, run):
        SupplyPlanLine = get_model("SupplyPlanLine")
        lines = await SupplyPlanLine.filter(run=run.id).order_by("bucket_date ASC").all()
        return {l.bucket_date: l for l in lines}


class TestNetting(PlanningRunTestBase):
    async def test_basic_netting_and_cumulative_projection(self):
        # 100 units of forecast demand in July; opening on-hand 20; safety 10.
        await self._forecast(date(2026, 7, 1), date(2026, 8, 1), 100)
        run = await self._make_run()
        await run.action_compute()

        run = await get_model("PlanningRun").filter(id=run.id).first()
        self.assertEqual(run.state, "Computed")

        lines = await self._lines_by_bucket(run)
        # Three monthly buckets: Jun, Jul, Aug.
        self.assertEqual(sorted(lines.keys()), [date(2026, 6, 1), date(2026, 7, 1), date(2026, 8, 1)])

        june = lines[date(2026, 6, 1)]
        july = lines[date(2026, 7, 1)]
        august = lines[date(2026, 8, 1)]

        # June: nothing happens, projection stays at opening 20.
        self.assertAlmostEqual(june.net_requirement, 0.0)
        self.assertAlmostEqual(june.suggested_qty, 0.0)
        self.assertAlmostEqual(june.projected_on_hand, 20.0)

        # July: 20 on hand - 100 demand = -80; to reach safety 10 we need 90.
        self.assertAlmostEqual(july.forecast_demand, 100.0)
        self.assertAlmostEqual(july.net_requirement, 90.0)
        self.assertAlmostEqual(july.suggested_qty, 90.0)
        self.assertAlmostEqual(july.projected_on_hand, 10.0)  # -80 + 90
        self.assertEqual(july.suggested_action, "Transfer")
        # Release date = bucket start - lead time (7 days).
        self.assertEqual(july.release_date, date(2026, 6, 24))

        # August: opening carries the cumulative 10 -> already at safety.
        self.assertAlmostEqual(august.opening_qty, 10.0)
        self.assertAlmostEqual(august.net_requirement, 0.0)

    async def test_lot_sizing_rounds_up_to_multiple(self):
        run = await self._make_run()
        # Pure helper exposed for exactly this check.
        self.assertAlmostEqual(run.lot_size(90, 25), 100.0)  # ceil(90/25)*25
        self.assertAlmostEqual(run.lot_size(90, 1), 90.0)
        self.assertAlmostEqual(run.lot_size(0, 25), 0.0)

        # And end-to-end through a rule with quantity_multiple 25.
        await self.rule.update(quantity_multiple=25)
        await self._forecast(date(2026, 7, 1), date(2026, 8, 1), 100)
        await run.action_compute()
        july = (await self._lines_by_bucket(run))[date(2026, 7, 1)]
        self.assertAlmostEqual(july.net_requirement, 90.0)
        self.assertAlmostEqual(july.suggested_qty, 100.0)  # rounded up to 25s

    async def test_scheduled_receipts_reduce_requirement(self):
        # 100 demand in July, but a 50-unit receipt also lands in July.
        await self._forecast(date(2026, 7, 1), date(2026, 8, 1), 100)
        await self._pending_move(
            self.source_location,
            self.stock_location,
            50,
            datetime(2026, 7, 10),
        )
        run = await self._make_run()
        await run.action_compute()
        july = (await self._lines_by_bucket(run))[date(2026, 7, 1)]
        self.assertAlmostEqual(july.scheduled_receipts, 50.0)
        # 20 + 50 - 100 = -30; need 40 to reach safety 10.
        self.assertAlmostEqual(july.net_requirement, 40.0)
        self.assertAlmostEqual(july.suggested_qty, 40.0)

    async def test_consume_forecast_uses_max_of_forecast_and_actual(self):
        # Forecast 100 in July; a confirmed outgoing move of 150 in August.
        await self._forecast(date(2026, 7, 1), date(2026, 8, 1), 100)
        await self._pending_move(
            self.stock_location,
            self.customer_location,
            150,
            datetime(2026, 8, 12),
        )
        run = await self._make_run()
        await run.action_compute()
        lines = await self._lines_by_bucket(run)
        july = lines[date(2026, 7, 1)]
        august = lines[date(2026, 8, 1)]

        # July demand is the forecast (no actual that month).
        self.assertAlmostEqual(july.actual_demand, 0.0)
        self.assertAlmostEqual(july.forecast_demand, 100.0)
        # August: forecast 0 but actual 150 -> gross demand 150 (max, not sum).
        self.assertAlmostEqual(august.forecast_demand, 0.0)
        self.assertAlmostEqual(august.actual_demand, 150.0)
        # Opening Aug = July projection (10); 10 - 150 = -140; need 150 to safety.
        self.assertAlmostEqual(august.net_requirement, 150.0)
        self.assertAlmostEqual(august.suggested_qty, 150.0)

    async def test_horizon_and_bucket_are_flexible(self):
        # Not locked to "4 months": the bucket size and horizon length drive the
        # number of planning buckets.
        run = await self._make_run()
        await run.action_compute()
        self.assertEqual(len(await self._lines_by_bucket(run)), 3)  # 3 months

        await run.update(horizon_periods=6)
        await run.action_compute()
        self.assertEqual(len(await self._lines_by_bucket(run)), 6)  # 6 months

        await run.update(bucket="Week", horizon_periods=8)
        await run.action_compute()
        self.assertEqual(len(await self._lines_by_bucket(run)), 8)  # 8 weeks

    # NOTE: the "Manufacture supply route → Manufacture action" case lives in the
    # mrp_capacity suite (TestManufactureNetting). The "Manufacture" route action is
    # registered by the mrp module via `_selection_add`, and mrp is not a dependency
    # of inventory_planning — so it can only be exercised from the bridge module whose
    # dependency closure includes both the netting engine and mrp.

    async def test_recompute_is_deterministic(self):
        await self._forecast(date(2026, 7, 1), date(2026, 8, 1), 100)
        run = await self._make_run()
        await run.action_compute()
        first = await self._snapshot(run)
        await run.action_compute()  # second run, identical inputs
        second = await self._snapshot(run)
        self.assertEqual(first, second)

    async def _snapshot(self, run):
        lines = await self._lines_by_bucket(run)
        return [
            (
                d.isoformat(),
                round(l.forecast_demand, 4),
                round(l.net_requirement, 4),
                round(l.suggested_qty, 4),
                round(l.projected_on_hand, 4),
            )
            for d, l in sorted(lines.items())
        ]


class TestConfirm(PlanningRunTestBase):
    async def test_confirm_selected_creates_transfer(self):
        Transfer = get_model("Transfer")
        SupplyPlanLine = get_model("SupplyPlanLine")

        await self._forecast(date(2026, 7, 1), date(2026, 8, 1), 100)
        run = await self._make_run()
        await run.action_compute()

        before = len(await Transfer.filter(warehouse=self.warehouse).all())

        july = (await self._lines_by_bucket(run))[date(2026, 7, 1)]
        await july.update(selected=True)

        result = await run.action_confirm_selected()
        self.assertEqual(result["created"], 1)

        after = await Transfer.filter(warehouse=self.warehouse).all()
        self.assertEqual(len(after) - before, 1)

        # The line is now flagged confirmed; the standing plan stays Computed so
        # it can keep being refreshed (confirming lines must not lock it).
        july = await SupplyPlanLine.filter(id=july.id).first()
        self.assertTrue(july.confirmed)
        run = await get_model("PlanningRun").filter(id=run.id).first()
        self.assertEqual(run.state, "Computed")

    async def test_confirm_skips_unorderable_product(self):
        # A product whose order can't be created (Transfer rule with no source
        # location) must be skipped and reported, not abort the whole batch.
        ReplenishmentRule = get_model("ReplenishmentRule")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        SupplyPlanLine = get_model("SupplyPlanLine")

        product = await Product.create(
            name="Unroutable Widget",
            product_type="Storable",
            tracking="None",
        )
        variant = await ProductVariant.filter(product=product).first()
        await ReplenishmentRule.create(
            product_variant=variant,
            location=self.stock_location,
            warehouse=self.warehouse,
            minimum_qty=100,
            maximum_qty=100,
            quantity_multiple=1,
            replenish_method="Transfer",  # no source_location -> _create_transfer raises
        )
        run = await self._make_run()
        await run.action_compute()

        line = (
            await SupplyPlanLine.filter(
                run=run.id,
                product_variant=variant.id,
            )
            .order_by("suggested_qty DESC")
            .first()
        )
        self.assertGreater(line.suggested_qty, 0)

        result = await run.action_confirm_selected(line_ids=[line.id])
        self.assertEqual(result["created"], 0)
        self.assertGreaterEqual(len(result["failed"]), 1)
        self.assertIn("Source location", result["failed"][0]["reason"])

    async def test_confirm_skips_already_confirmed(self):
        await self._forecast(date(2026, 7, 1), date(2026, 8, 1), 100)
        run = await self._make_run()
        await run.action_compute()
        july = (await self._lines_by_bucket(run))[date(2026, 7, 1)]
        await july.update(selected=True)
        await run.action_confirm_selected()

        # Confirming again must not create a second order for the same line.
        Transfer = get_model("Transfer")
        before = len(await Transfer.filter(warehouse=self.warehouse).all())
        result = await run.action_confirm_selected(line_ids=[july.id])
        self.assertEqual(result["created"], 0)
        after = len(await Transfer.filter(warehouse=self.warehouse).all())
        self.assertEqual(after, before)
