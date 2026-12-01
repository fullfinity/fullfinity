# SPDX-License-Identifier: Apache-2.0
"""
Maintenance spare-parts bridge tests.

Covers the virtual Maintenance consumption location, part consumption when a request
reaches a closing stage, return-to-stock on reopen, consume-on-add for a part added to
an already-closed request, and the parts-cost rollup.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestMaintenancePartsBridge(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.warehouse = await get_model("Warehouse").filter().first()
        cls.stock_loc = None
        if cls.warehouse:
            await cls.warehouse.fetch_related("location_stock")
            cls.stock_loc = cls.warehouse.location_stock
        cls.variant = await get_model("ProductVariant").filter().first()
        cls.tech = await cls.ensure_admin_user()
        Stage = get_model("MaintenanceStage")
        cls.open_stage = await Stage.filter(is_done=False).order_by("sequence ASC").first()
        cls.done_stage = await Stage.filter(is_done=True, is_scrap=False).order_by("sequence ASC").first()

    async def _equipment(self):
        return await get_model("Equipment").create(name="Test Pump")

    async def _seed_stock(self, variant, qty):
        await get_model("TransferMove").record(
            product_variant=variant, quantity=qty, dest_location=self.stock_loc,
            move_type="Receipt", origin="maintenance-parts-test-seed",
        )

    async def _on_hand(self, variant):
        level = await get_model("StockLevel").filter(
            product_variant=variant, location=self.stock_loc,
        ).first()
        return level.quantity if level else 0.0

    async def _reload(self, request):
        return await get_model("MaintenanceRequest").filter(id=request.id).first()

    async def _request(self, **extra):
        equipment = await self._equipment()
        vals = dict(name="Fix pump", equipment=equipment, technician=self.tech,
                    stage=self.open_stage, warehouse=self.warehouse, source_location=self.stock_loc)
        vals.update(extra)
        return await get_model("MaintenanceRequest").create(**vals)

    # ------------------------------------------------------------ location
    async def test_ensure_maintenance_location(self):
        if not self.warehouse:
            self.skipTest("no warehouse fixture")
        loc = await self.warehouse.ensure_maintenance_location()
        self.assertIsNotNone(loc)
        self.assertEqual(loc.location_type, "Production")
        # Idempotent — a second call returns the same location.
        again = await self.warehouse.ensure_maintenance_location()
        self.assertEqual(loc.id, again.id)

    # ------------------------------------------------------------ consumption
    async def test_done_consumes_part(self):
        if not (self.warehouse and self.stock_loc and self.variant and self.done_stage):
            self.skipTest("missing fixtures")
        Line = get_model("MaintenancePartLine")
        await self._seed_stock(self.variant, 5.0)
        before = await self._on_hand(self.variant)

        request = await self._request()
        line = await Line.create(
            request=request, product_variant=self.variant, description="Seal kit", quantity=2.0,
        )
        # Still open — nothing moved yet.
        line = await get_model("MaintenancePartLine").filter(id=line.id).first()
        self.assertFalse(line.move_done)

        await request.update(stage=self.done_stage)
        line = await get_model("MaintenancePartLine").filter(id=line.id).first()
        self.assertTrue(line.move_done, "part should be consumed on close")
        self.assertIsNotNone(line.transfer_move_id)
        after = await self._on_hand(self.variant)
        self.assertAlmostEqual(before - after, 2.0, places=2)

    async def test_reopen_returns_part(self):
        if not (self.warehouse and self.stock_loc and self.variant and self.done_stage and self.open_stage):
            self.skipTest("missing fixtures")
        Line = get_model("MaintenancePartLine")
        await self._seed_stock(self.variant, 5.0)
        request = await self._request()
        await Line.create(request=request, product_variant=self.variant, description="Seal", quantity=1.0)
        await request.update(stage=self.done_stage)
        consumed = await self._on_hand(self.variant)

        await request.update(stage=self.open_stage)
        returned = await self._on_hand(self.variant)
        self.assertAlmostEqual(returned - consumed, 1.0, places=2)
        line = await Line.filter(request=request).first()
        self.assertFalse(line.move_done, "part should be returned on reopen")

    async def test_add_part_to_closed_request_consumes_now(self):
        if not (self.warehouse and self.stock_loc and self.variant and self.done_stage):
            self.skipTest("missing fixtures")
        Line = get_model("MaintenancePartLine")
        await self._seed_stock(self.variant, 5.0)
        request = await self._request()
        await request.update(stage=self.done_stage)
        before = await self._on_hand(self.variant)
        line = await Line.create(
            request=request, product_variant=self.variant, description="Extra bolt", quantity=1.0,
        )
        line = await Line.filter(id=line.id).first()
        self.assertTrue(line.move_done, "part added after close should consume immediately")
        after = await self._on_hand(self.variant)
        self.assertAlmostEqual(before - after, 1.0, places=2)

    # ------------------------------------------------------------ rollup
    async def test_parts_cost_rollup(self):
        if not self.variant:
            self.skipTest("no variant fixture")
        Line = get_model("MaintenancePartLine")
        request = await self._request()
        await Line.create(request=request, product_variant=self.variant,
                          description="A", quantity=2.0, unit_cost=3.0)
        await Line.create(request=request, product_variant=self.variant,
                          description="B", quantity=1.0, unit_cost=4.0)
        request = await self._reload(request)
        self.assertAlmostEqual(request.parts_cost, 10.0, places=2)

    async def test_zero_quantity_rejected(self):
        if not self.variant:
            self.skipTest("no variant fixture")
        request = await self._request()
        with self.assertRaises(UserError):
            await get_model("MaintenancePartLine").create(
                request=request, product_variant=self.variant, description="Bad", quantity=0.0,
            )
