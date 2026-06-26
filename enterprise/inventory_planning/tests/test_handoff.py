"""Tests for the reorder-point <-> supply-plan hand-off.

A rule flagged `planning_managed` is owned by the supply plan, so the
reorder-point cron must skip it (avoids double-creating supply). This is a
per-rule decision — no global toggle.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory_planning -k "test_handoff"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestPlanningHandoff(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ReplenishmentRule = get_model("ReplenishmentRule")

        self.company = await Company.create(name="Handoff Co")
        self.warehouse = await Warehouse.create(
            name="Handoff WH",
            code="HOF",
            company=self.company,
        )
        await self.warehouse.fetch_related("location_stock")
        self.stock_location = self.warehouse.location_stock

        self.product = await Product.create(
            name="Handoff Product",
            product_type="Storable",
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Below minimum, so the reorder-point cron *would* act on it.
        self.rule = await ReplenishmentRule.create(
            product_variant=self.variant,
            location=self.stock_location,
            warehouse=self.warehouse,
            minimum_qty=10,
            maximum_qty=20,
            quantity_multiple=1,
            replenish_method="Transfer",
            planning_managed=True,
        )

    async def test_field_added_via_inherit(self):
        rule = await get_model("ReplenishmentRule").filter(id=self.rule.id).first()
        self.assertTrue(rule.planning_managed)

    async def test_cron_skips_planning_managed_rule(self):
        ReplenishmentRule = get_model("ReplenishmentRule")
        # No source location/stock -> if the cron *did* act it would raise.
        # Skipping the plan-managed rule means a clean zero-created result.
        created = await ReplenishmentRule.run_scheduled_replenishment()
        self.assertEqual(created, 0)

    async def test_cron_acts_on_unmanaged_rule(self):
        ReplenishmentRule = get_model("ReplenishmentRule")
        await self.rule.update(planning_managed=False)
        # Not plan-managed -> the cron attempts to act. With no source location
        # a Transfer replenishment raises, which proves it was *not* skipped.
        with self.assertRaises(Exception):
            await ReplenishmentRule.run_scheduled_replenishment()
