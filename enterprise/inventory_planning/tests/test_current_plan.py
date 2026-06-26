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
from fullfinity.engine.base import get_model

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
            product_type="Storable",
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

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
        result = await PlanningRun.open_planning()
        self.assertFalse(result["has_data"])
        self.assertGreater(result["candidate_count"], 0)

    async def test_get_or_create_current_is_idempotent(self):
        PlanningRun = get_model("PlanningRun")
        run1 = await PlanningRun.get_or_create_current(company_id=self.company.id)
        run2 = await PlanningRun.get_or_create_current(company_id=self.company.id)
        self.assertEqual(run1.id, run2.id)

    async def test_generate_now_builds_full_plan(self):
        PlanningRun = get_model("PlanningRun")
        ForecastProfile = get_model("ForecastProfile")
        DemandForecast = get_model("DemandForecast")
        SupplyPlanLine = get_model("SupplyPlanLine")

        await self._seed_sales()

        # No forecast profile exists yet — generate_now must create a default
        # one, forecast from sales history, and compute the plan in one call.
        result = await PlanningRun.generate_now()
        self.assertIsNotNone(result["run_id"])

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
