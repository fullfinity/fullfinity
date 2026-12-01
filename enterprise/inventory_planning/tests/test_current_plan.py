# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Tests for the standing 'current plan' + one-click generation.

There is no document to create: `open_planning` resolves (or lazily creates)
the single plan, and `generate_now` does the first run (default profile ->
forecasts from sales history -> compute) so a fresh install yields a full plan
immediately rather than an empty screen.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory_planning -k "test_current_plan"
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, as_company
from fullfinity.engine.context import env_ctx

from fullfinity.enterprise.inventory_planning.models.bucketing import build_history_buckets


class TestCurrentPlan(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Contact = get_model("Contact")

        self.company = await Company.create(name="CurrentPlan Co")
        self.warehouse = await Warehouse.create(
            name="CurrentPlan WH",
            code="CPN",
            company=self.company,
        )
        self.customer = await Contact.create(name="CurrentPlan Customer", is_customer=True)
        self.product = await Product.create(
            name="CurrentPlan Product",
            track_inventory=True,
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        self._orig_companies = env_ctx.get().active_company_ids

    async def tearDown(self):
        # Restore active-company context so a test that plans under CurrentPlan Co
        # doesn't leak that scope into the next test (env state isn't rolled back).
        env_ctx.get().active_company_ids = self._orig_companies

    def _plan_as_company(self):
        """Act for this test's own company for the rest of the test.

        Planning resolves the standing plan for the company being *acted for*, so the
        scope has to be stated with `as_company` — setting `active_company_ids` alone
        only narrows what is visible and leaves the acting company as the user's default.
        Returned as a context manager the caller enters.
        """
        env_ctx.get().active_company_ids = [self.company.id]
        return as_company(self.company.id)

    async def _seed_sales(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        for period_start, _ in build_history_buckets(date.today(), 12, "Month"):
            order = await SaleOrder.create(
                contact=self.customer,
                company=self.company,
                warehouse=self.warehouse,
                date=period_start,
                state="Confirmed",
            )
            await SaleOrderLine.create(
                order=order,
                product_variant=self.variant,
                quantity=100,
                display_type="Product",
                description="CurrentPlan Product",
            )

    async def test_open_planning_empty_first_run(self):
        PlanningRun = get_model("PlanningRun")
        # Scope to THIS test's own company, like every sibling test. open_planning()
        # resolves the plan for the selected company, so without this it resolved to
        # whichever plan happened to exist database-wide — including one a sibling test
        # (or the scheduled recompute, which plans every company) had already computed.
        # The assertion below is "a fresh company's first open is empty", which only means
        # anything against this test's own company.
        with self._plan_as_company():
            result = await PlanningRun.open_planning()
        # A standing plan is lazily created, but nothing has been computed yet
        # (candidate_count may reflect demo data in the test DB — not asserted).
        self.assertIsNotNone(result["run_id"])
        self.assertFalse(result["has_data"])
        self.assertEqual(result["grid"]["products"], [])

    async def test_open_planning_offers_generate_with_sales_history(self):
        # Sales history but NO reorder rules and NO forecasts yet. The first-run
        # state must still offer "Generate" (count > 0) — you do not need
        # reorder rules to plan; sales history is enough.
        PlanningRun = get_model("PlanningRun")
        await self._seed_sales()
        with self._plan_as_company():
            result = await PlanningRun.open_planning()
        self.assertFalse(result["has_data"])
        self.assertGreater(result["candidate_count"], 0)

    async def test_get_or_create_current_is_idempotent(self):
        PlanningRun = get_model("PlanningRun")
        run1 = await PlanningRun.get_or_create_current(company_id=self.company.id)
        run2 = await PlanningRun.get_or_create_current(company_id=self.company.id)
        self.assertEqual(run1.id, run2.id)

    async def test_the_standing_plan_plans_from_today(self):
        # Its periods start at its run date, which used to stay at the day the plan was
        # first created — so it recomputed the same, eventually past, months forever (#166).
        PlanningRun = get_model("PlanningRun")
        run = await PlanningRun.get_or_create_current(company_id=self.company.id)
        await run.update(run_date=date(2025, 1, 15), state="Computed")
        again = await PlanningRun.get_or_create_current(company_id=self.company.id)
        self.assertEqual(again.id, run.id)
        self.assertEqual(again.run_date, date.today())

    async def test_generate_now_builds_full_plan(self):
        PlanningRun = get_model("PlanningRun")
        ForecastProfile = get_model("ForecastProfile")
        DemandForecast = get_model("DemandForecast")
        SupplyPlanLine = get_model("SupplyPlanLine")

        await self._seed_sales()

        # generate_now plans for the company it is acting for; run it under CurrentPlan Co
        # so its seeded sales are the ones forecast (forecasting scopes history by company).
        with self._plan_as_company():
            # No forecast profile exists yet — generate_now must create a default
            # one, forecast from sales history, and compute the plan in one call.
            result = await PlanningRun.generate_now()
        self.assertIsNotNone(result["run_id"])
        self.assertTrue(result["has_data"])
        self.assertIsNone(result["reason"])
        self.assertGreater(result["forecasts_written"], 0)

        # A default profile was created.
        profiles = await ForecastProfile.filter(is_default=True).all()
        self.assertGreaterEqual(len(profiles), 1)

        # Forecasts were generated from the 100/month sales history.
        forecasts = await DemandForecast.filter(
            product_variant=self.variant,
            warehouse=self.warehouse,
        ).all()
        self.assertGreater(len(forecasts), 0)

        # The plan has a suggestion for our product (demand 100, no stock).
        lines = await SupplyPlanLine.filter(
            run=result["run_id"],
            product_variant=self.variant,
        ).all()
        self.assertGreater(len(lines), 0)
        self.assertTrue(any((l.suggested_qty or 0) > 0 for l in lines))

        # And the grid now reports data.
        grid = result["grid"]
        self.assertTrue(any(p["variant_id"] == self.variant.id for p in grid["products"]))

    async def test_generate_now_plans_a_days_old_database(self):
        """A brand-new install whose only sales are from this week still gets a plan.

        The regression: every history bucket is a *complete* month, so a database seeded
        days ago had all of its demand inside the open month, generated zero forecasts,
        computed zero plan lines, and re-rendered the same "No plan yet" screen — the
        Generate button appeared to do nothing while both calls returned 200.
        """
        PlanningRun = get_model("PlanningRun")
        SupplyPlanLine = get_model("SupplyPlanLine")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        today = date.today()
        if today.day == 1:
            self.skipTest("No elapsed day in the open month; last month's bucket carries the fit.")

        # Sales only in the current, still-open month — no closed history whatsoever.
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company,
            warehouse=self.warehouse,
            date=today.replace(day=1),
            state="Confirmed",
        )
        await SaleOrderLine.create(
            order=order,
            product_variant=self.variant,
            quantity=25,
            display_type="Product",
            description="CurrentPlan Product",
        )

        with self._plan_as_company():
            result = await PlanningRun.generate_now()

        self.assertTrue(result["has_data"], result["reason"])
        self.assertGreater(result["forecasts_written"], 0)
        lines = await SupplyPlanLine.filter(
            run=result["run_id"],
            product_variant=self.variant,
        ).all()
        self.assertTrue(any((l.suggested_qty or 0) > 0 for l in lines))

    async def test_generate_now_reports_when_there_is_nothing_to_plan(self):
        """Generating with no demand and no rules must SAY so, not fail silently."""
        PlanningRun = get_model("PlanningRun")
        with self._plan_as_company():
            result = await PlanningRun.generate_now()
        self.assertFalse(result["has_data"])
        self.assertEqual(result["forecasts_written"], 0)
        self.assertTrue(result["reason"])
