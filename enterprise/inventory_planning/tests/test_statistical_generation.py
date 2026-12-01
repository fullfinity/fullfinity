# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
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
            track_inventory=True,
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

    async def test_open_period_seeds_forecast_when_no_closed_history(self):
        """A product that only started selling this month still gets a forecast.

        History buckets deliberately exclude the current, half-finished period — so a
        database whose entire sales history sits inside it produced zero forecasts, zero
        plan lines, and a Planning screen that stayed empty no matter how often you hit
        Generate. The open period's run rate is carried forward instead.
        """
        today = date.today()
        if today.day == 1:
            self.skipTest("No elapsed day in the open month; last month's bucket carries the fit.")

        ProductVariant = get_model("ProductVariant")
        Product = get_model("Product")
        product = await Product.create(name="Brand New Product", track_inventory=True, tracking="None")
        variant = await ProductVariant.filter(product=product).first()

        # 30 units sold so far this month — nothing in any closed bucket.
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company,
            warehouse=self.warehouse,
            date=today.replace(day=1),
            state="Confirmed",
        )
        await SaleOrderLine.create(
            order=order,
            product_variant=variant,
            quantity=30,
            display_type="Product",
            description="Brand New Product",
        )

        profile = await self._make_profile()
        await profile.action_generate()

        DemandForecast = get_model("DemandForecast")
        rows = (
            await DemandForecast.filter(product_variant=variant, warehouse=self.warehouse)
            .order_by("period_start ASC")
            .all()
        )
        self.assertEqual(len(rows), 3)  # 3 horizon buckets
        elapsed = today.day - 1
        period_days = (build_forward_buckets(today.replace(day=1), 1, "Month")[0][1] - today.replace(day=1)).days
        expected = 30.0 / elapsed * period_days
        for row in rows:
            self.assertEqual(row.forecast_type, "Statistical")
            self.assertAlmostEqual(row.quantity, expected, places=2)

    async def test_closed_history_wins_over_open_period_run_rate(self):
        """The run rate is a fallback, never an input to the statistical fit."""
        today = date.today()
        if today.day == 1:
            self.skipTest("No elapsed day in the open month; there is no run rate to ignore.")

        # A wild spike in the open month on the product that already has 12 months of
        # steady 100/month history. The fit must be unmoved.
        await self._confirmed_order(today.replace(day=1), 5000)

        profile = await self._make_profile()
        await profile.action_generate()
        for row in await self._forecasts():
            self.assertAlmostEqual(row.quantity, 100.0, places=2)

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


class TestProfilePrecedence(StatGenTestBase):
    """Each product is forecast by its most specific profile only (#165)."""

    async def test_category_profile_takes_the_product_from_the_default(self):
        ProductCategory = get_model("ProductCategory")
        category = await ProductCategory.create(name="StatGen Category")
        await self.product.update(category=category)
        default = await self._make_profile(name="StatGen Default", is_default=True)
        weekly = await self._make_profile(
            name="StatGen Weekly", is_default=False, product_category=category, bucket="Week", horizon_periods=4,
        )
        # The default runs first in the scheduled order; it must leave this product alone,
        # or its monthly forecasts are planned on top of the category's weekly ones.
        await default.action_generate()
        await weekly.action_generate()
        rows = await self._forecasts()
        self.assertTrue(rows)
        self.assertEqual({r.bucket for r in rows}, {"Week"})

    async def test_a_second_default_forecasts_nothing(self):
        await self._make_profile(name="StatGen Default", is_default=True)
        other = await self._make_profile(name="StatGen Other", is_default=False)
        self.assertEqual(await other.action_generate(), 0)
        self.assertEqual(await self._forecasts(), [])


class TestNewProductHistory(StatGenTestBase):
    """A product's history starts at its first sale (#168)."""

    async def test_months_before_the_first_sale_are_not_zero_demand(self):
        # A second product, selling 60 a month for the last two complete months only.
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        product = await Product.create(name="StatGen Launch", track_inventory=True, tracking="None")
        self.variant = await ProductVariant.filter(product=product).first()
        for period_start, _ in self.history_buckets[-2:]:
            await self._confirmed_order(period_start, 60)

        profile = await self._make_profile(ma_window=3)
        await profile.action_generate()
        rows = await self._forecasts()
        self.assertTrue(rows)
        # Averaged with a pre-launch zero it would be 40.
        for row in rows:
            self.assertAlmostEqual(row.quantity, 60.0, places=2)


class TestOnlyStockedProducts(StatGenTestBase):
    """A service or charge has nothing to stock, so it is not forecast (#169)."""

    async def test_a_service_is_not_forecast(self):
        await self.product.update(track_inventory=False)
        profile = await self._make_profile()
        self.assertEqual(await profile.action_generate(), 0)
        self.assertEqual(await self._forecasts(), [])
