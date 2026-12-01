# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Multi-level planning netting over MANUFACTURED subassemblies.

Base planning explodes a bill and nets each level against that level's own on-hand, and its
explosion asks `find_bom` without a type filter — so it handles kit bills and production
bills alike. The netting itself, though, only means something for a subassembly that can sit
on a shelf: a kit is never stocked (it explodes whenever it moves), so a kit level always
nets against nothing.

A stocked product carrying a bill of materials is therefore a manufactured one, which needs a
production bill — which arrives with mrp. `inventory_planning` depends on inventory and sales
only, so this state is unrepresentable inside its own dependency graph and the netting path is
unreachable from its tests. It lives here instead: this module is the only one that depends on
both planning and manufacturing.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp_capacity -k netting
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestPlanningNetsManufacturedSubassemblies(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Currency = get_model("Currency")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")

        currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        self.company = await Company.create(name="NET Co", currency=currency)
        self.warehouse = await Warehouse.create(name="NET WH", code="NETW", company=self.company)
        await self.warehouse.fetch_related("location_stock")

        self.fg = await self._variant("NET Finished Good")
        self.sub = await self._variant("NET Sub Assembly")
        self.raw = await self._variant("NET Raw Material")

        # FG = 2 x SUB ; SUB = 3 x RAW, both MANUFACTURED — so every level is stocked and
        # can net against its own on-hand, which is the whole point of this file.
        fg_bom = await Bom.create(product=self.fg.product, quantity=1)
        await BomLine.create(bom=fg_bom, component_variant=self.sub, quantity=2)
        sub_bom = await Bom.create(product=self.sub.product, quantity=1)
        await BomLine.create(bom=sub_bom, component_variant=self.raw, quantity=3)

    async def _variant(self, name):
        product = await get_model("Product").create(
            name=name, track_inventory=True, tracking="None", company=self.company
        )
        return await get_model("ProductVariant").filter(product=product).first()

    async def _run(self):
        run = await get_model("PlanningRun").create(
            name="NET Run",
            run_date=date(2026, 6, 1),
            bucket="Month",
            horizon_periods=3,
            warehouse=self.warehouse,
            company=self.company,
        )
        await run.action_compute()
        return run

    async def _line(self, run, variant, bucket_date):
        return await get_model("SupplyPlanLine").filter(
            run=run.id, product_variant=variant.id, bucket_date=bucket_date
        ).first()

    async def test_on_hand_subassembly_reduces_downstream_demand(self):
        """5 SUB already built means 15 to make, and raw demand follows the 15 — not 20."""
        await get_model("StockLevel").create(
            product_variant=self.sub,
            location=self.warehouse.location_stock,
            quantity=5,
        )
        await get_model("DemandForecast").create(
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
