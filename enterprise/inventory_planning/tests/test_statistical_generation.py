"""Integration tests for statistical forecast generation.

Verifies that history is read from confirmed sales, that generation is
idempotent, and — critically — that manual overrides are preserved across
re-generation while the statistical reference value still refreshes.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory_planning -k "test_statistical_generation"
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

from fullfinity.enterprise.inventory_planning.models.bucketing import (
    build_forward_buckets,
    build_history_buckets,
)


class StatGenTestBase(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Contact = get_model("Contact")

        self.company = await Company.create(name="StatGen Co")
        self.warehouse = await Warehouse.create(
            name="StatGen WH",
            code="SGN",
            company=self.company,
        )
        self.customer = await Contact.create(name="StatGen Customer", is_customer=True)
        self.product = await Product.create(
            name="StatGen Product",
            product_type="Storable",
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        # One confirmed order of 100 units per complete history month.
        self.history_buckets = build_history_buckets(date.today(), 12, "Month")
        for period_start, _ in self.history_buckets:
            await self._confirmed_order(period_start, 100)

    async def _confirmed_order(self, when, qty):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company,
            warehouse=self.warehouse,
            date=when,
            state="Confirmed",
        )
        await SaleOrderLine.create(
            order=order,
            product_variant=self.variant,
            quantity=qty,
            display_type="Product",
            description="StatGen Product",
        )
        return order

    async def _make_profile(self, method="Moving Average", **kwargs):
        ForecastProfile = get_model("ForecastProfile")
        defaults = dict(
            name="StatGen Profile",
            forecast_method=method,
            bucket="Month",
            history_periods=12,
            horizon_periods=3,
            ma_window=3,
            is_default=True,
            company=self.company,
        )
        defaults.update(kwargs)
        return await ForecastProfile.create(**defaults)

    async def _forecasts(self):
        DemandForecast = get_model("DemandForecast")
        return (
            await DemandForecast.filter(
                product_variant=self.variant,
                warehouse=self.warehouse,
            )
            .order_by("period_start ASC")
            .all()
        )


class TestStatisticalGeneration(StatGenTestBase):
    async def test_generates_from_sales_history(self):
        profile = await self._make_profile()
        written = await profile.action_generate()
        self.assertEqual(written, 3)  # 3 horizon buckets

        rows = await self._forecasts()
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertEqual(row.forecast_type, "Statistical")
            # Constant demand of 100 -> moving average forecast of 100.
            self.assertAlmostEqual(row.quantity, 100.0, places=2)
            self.assertAlmostEqual(row.statistical_qty, 100.0, places=2)

    async def test_generation_is_idempotent(self):
        profile = await self._make_profile()
        await profile.action_generate()
        first = await self._forecasts()
        await profile.action_generate()
        second = await self._forecasts()
        # Same number of rows, same values — no duplication.
        self.assertEqual(len(first), len(second))
        self.assertEqual(
            [(r.period_start, round(r.quantity, 4)) for r in first],
            [(r.period_start, round(r.quantity, 4)) for r in second],
        )

    async def test_manual_override_preserved_on_regeneration(self):
        profile = await self._make_profile()
        await profile.action_generate()
        rows = await self._forecasts()
        target = rows[0]

        # Planner overrides the first bucket's forecast.
        await target.update(quantity=999.0)
        target = await get_model("DemandForecast").filter(id=target.id).first()
        self.assertTrue(target.is_overridden)

        # Re-generation must keep the override but refresh the statistical value.
        await profile.action_generate()
        target = await get_model("DemandForecast").filter(id=target.id).first()
        self.assertAlmostEqual(target.quantity, 999.0, places=2)
        self.assertAlmostEqual(target.statistical_qty, 100.0, places=2)

        # Untouched rows still track the statistical value.
        rows = await self._forecasts()
        for row in rows[1:]:
            self.assertAlmostEqual(row.quantity, row.statistical_qty, places=2)

    async def test_manual_forecast_type_never_clobbered(self):
        DemandForecast = get_model("DemandForecast")
        # A purely manual forecast sitting on the *first forward bucket* — the
        # exact period generation will try to write, so this exercises the
        # "Manual wins" branch of the upsert.
        anchor = date.today().replace(day=1)
        future_start, future_end = build_forward_buckets(anchor, 1, "Month")[0]
        manual = await DemandForecast.create(
            product_variant=self.variant,
            warehouse=self.warehouse,
            bucket="Month",
            period_start=future_start,
            period_end=future_end,
            quantity=42.0,
            forecast_type="Manual",
            company=self.company,
        )
        profile = await self._make_profile()
        await profile.action_generate()
        manual = await DemandForecast.filter(id=manual.id).first()
        # Manual quantity untouched even though it sits in the history window.
        self.assertAlmostEqual(manual.quantity, 42.0, places=2)
        self.assertEqual(manual.forecast_type, "Manual")
