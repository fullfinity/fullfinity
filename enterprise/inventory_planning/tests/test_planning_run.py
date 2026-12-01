# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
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
            track_inventory=True,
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

    async def _forecast(self, period_start, period_end, qty, forecast_type="Manual", bucket="Month"):
        DemandForecast = get_model("DemandForecast")
        return await DemandForecast.create(
            product_variant=self.variant,
            warehouse=self.warehouse,
            bucket=bucket,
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

    async def _uom(self, rounding, name):
        """A unit of measure with an exact rounding step, owned by this test.

        Built rather than looked up: the shipped units are seed data whose rounding is a
        product decision that can change, and these tests are about the step itself.
        """
        UoM = get_model("UoM")
        return await UoM.create(
            name=f"{name} {uuid.uuid4().hex[:6]}",
            factor=1.0,
            rounding=rounding,
        )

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
        # A requirement already ON the multiple must not be pushed up a whole extra step
        # by binary-float noise: 4.08 / 0.001 evaluates to 4080.0000000000005.
        self.assertAlmostEqual(run.lot_size(4.08, 0.001), 4.08)
        self.assertAlmostEqual(run.lot_size(4.0801, 0.001), 4.081)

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

    async def test_quantities_respect_the_products_uom_rounding(self):
        """Every quantity on a plan row is expressible in the product's own unit.

        A product sold in whole Units cannot have 19.08 of anything — not a forecast, not
        a projected on-hand. The netting snaps each input to the UoM's rounding step so the
        arithmetic (and the running balance it carries forward) stays on that grid.
        """
        await self.product.update(uom=await self._uom(1.0, "Whole Unit"))
        # No order multiple: the UoM step is the only thing shaping the suggestion.
        await self.rule.update(quantity_multiple=0, minimum_qty=0)

        # A fractional forecast — exactly what a statistical run produces.
        await self._forecast(date(2026, 7, 1), date(2026, 8, 1), 100.4)
        run = await self._make_run()
        await run.action_compute()

        july = (await self._lines_by_bucket(run))[date(2026, 7, 1)]
        self.assertAlmostEqual(july.forecast_demand, 100.0)  # 100.4 units -> 100
        # 20 on hand - 100 demand = -80 short, safety 0 -> order 80, ending at 0.
        self.assertAlmostEqual(july.net_requirement, 80.0)
        self.assertAlmostEqual(july.suggested_qty, 80.0)
        self.assertAlmostEqual(july.projected_on_hand, 0.0)
        for line in (await self._lines_by_bucket(run)).values():
            for qty in (
                line.forecast_demand,
                line.actual_demand,
                line.net_requirement,
                line.suggested_qty,
                line.projected_on_hand,
                line.opening_qty,
            ):
                self.assertEqual(qty, round(qty), f"{qty} is not a whole Unit")

    async def test_finer_uom_is_not_forced_to_whole_units(self):
        """The UoM step is a floor on precision, never a promotion to whole numbers.

        The netting used to default the order multiple to 1.0 when no rule set one, which
        silently turned a 4.08 kg requirement into a 5 kg order.
        """
        await self.product.update(uom=await self._uom(0.001, "Test Kilogram"))
        await self.rule.update(quantity_multiple=0, minimum_qty=0)

        # 24.08 demand against 20 on hand -> 4.08 short, orderable to the gram.
        await self._forecast(date(2026, 7, 1), date(2026, 8, 1), 24.08)
        run = await self._make_run()
        await run.action_compute()

        july = (await self._lines_by_bucket(run))[date(2026, 7, 1)]
        self.assertAlmostEqual(july.forecast_demand, 24.08)
        self.assertAlmostEqual(july.net_requirement, 4.08)
        self.assertAlmostEqual(july.suggested_qty, 4.08)

    async def test_grid_reports_the_uom_step_for_display(self):
        """The grid payload skips serialize(), so it must carry the step itself."""
        await self.product.update(uom=await self._uom(1.0, "Whole Unit"))
        await self._forecast(date(2026, 7, 1), date(2026, 8, 1), 100)
        run = await self._make_run()
        await run.action_compute()

        grid = await get_model("SupplyPlanLine").grid_data(run_id=run.id)
        product = next(p for p in grid["products"] if p["variant_id"] == self.variant.id)
        self.assertAlmostEqual(product["uom_rounding"], 1.0)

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


class TestForecastPeriods(PlanningRunTestBase):
    """A forecast's period and the plan's buckets need not line up (#165)."""

    async def _week_run(self, start, periods=5):
        PlanningRun = get_model("PlanningRun")
        return await PlanningRun.create(
            name="Weekly Run",
            run_date=start,
            horizon_periods=periods,
            bucket="Week",
            warehouse=self.warehouse,
            company=self.company,
        )

    async def _forecast_by_bucket(self, run):
        return [round(l.forecast_demand, 4) for _, l in sorted((await self._lines_by_bucket(run)).items())]

    async def test_monthly_forecast_is_spread_over_a_weekly_plan(self):
        # 300 over June's 30 days is 10 a day: 70 a week, and 20 for the two June days of
        # the last week. Counted whole in the week its start fell in, it was [300, 0, …].
        await self._forecast(date(2026, 6, 1), date(2026, 7, 1), 300)
        run = await self._week_run(date(2026, 6, 1))
        await run.action_compute()
        self.assertEqual(await self._forecast_by_bucket(run), [70, 70, 70, 70, 20])

    async def test_a_month_already_under_way_is_planned(self):
        # The plan starts mid-June: the June forecast's remaining days still count.
        await self._forecast(date(2026, 6, 1), date(2026, 7, 1), 300)
        run = await self._week_run(date(2026, 6, 15), periods=2)
        await run.action_compute()
        self.assertEqual(await self._forecast_by_bucket(run), [70, 70])

    async def test_overlapping_forecasts_count_each_day_once(self):
        # A planner's week (20 a day) inside a generated month (10 a day) — and a generated
        # month written after the planner's week does not displace it.
        await self._forecast(date(2026, 6, 1), date(2026, 6, 8), 140, forecast_type="Manual", bucket="Week")
        await self._forecast(date(2026, 6, 1), date(2026, 7, 1), 300, forecast_type="Statistical")
        run = await self._make_run()
        await run.action_compute()
        june = (await self._lines_by_bucket(run))[date(2026, 6, 1)]
        self.assertAlmostEqual(june.forecast_demand, 140 + 23 * 10, places=4)

    async def test_overriding_a_week_leaves_the_month_alone(self):
        # The week of June 1 starts where the monthly forecast does; typing that week's
        # figure used to overwrite the month with it.
        month = await self._forecast(date(2026, 6, 1), date(2026, 7, 1), 300, forecast_type="Statistical")
        run = await self._week_run(date(2026, 6, 1), periods=2)
        await run.action_compute()
        await run.apply_forecast_override(self.variant.id, self.warehouse.id, "2026-06-01", 50)

        month = await get_model("DemandForecast").filter(id=month.id).first()
        self.assertEqual((month.bucket, month.quantity, month.forecast_type), ("Month", 300, "Statistical"))
        self.assertEqual(await self._forecast_by_bucket(run), [50, 70])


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
            track_inventory=True,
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
        self.assertIn("Source Location", result["failed"][0]["reason"])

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
