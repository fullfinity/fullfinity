# SPDX-License-Identifier: Apache-2.0
"""
Maintenance Workbench parts bridge tests.

Covers the Workbench extension hooks the bridge fills: the bootstrap carries the offline
`products` catalog, a visit patch with a `parts` array (the generic `type: list` capture)
creates part lines (cost/UoM resolved server-side), the sync is idempotent, and a same-patch
close consumes the parts.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestWorkbenchParts(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.tech = await cls.ensure_admin_user()
        cls.warehouse = await get_model("Warehouse").filter().first()
        cls.stock_loc = None
        if cls.warehouse:
            await cls.warehouse.fetch_related("location_stock")
            cls.stock_loc = cls.warehouse.location_stock
        cls.variant = await cls._ensure_tracked_variant()
        Stage = get_model("MaintenanceStage")
        cls.open_stage = await Stage.filter(is_done=False).order_by("sequence ASC").first()
        cls.done_stage = await Stage.filter(is_done=True, is_scrap=False).order_by("sequence ASC").first()

    @classmethod
    async def _ensure_tracked_variant(cls):
        ProductVariant = get_model("ProductVariant")
        v = await ProductVariant.filter(product__track_inventory=True).first()
        if v:
            return v
        product = await get_model("Product").create(name="Test Seal Kit", track_inventory=True)
        return await ProductVariant.filter(product=product).first()

    async def _request(self, **extra):
        equipment = await get_model("Equipment").create(name="Test Boiler")
        vals = dict(name="Fix boiler", equipment=equipment, technician=self.tech,
                    stage=self.open_stage, warehouse=self.warehouse, source_location=self.stock_loc)
        vals.update(extra)
        return await get_model("MaintenanceRequest").create(**vals)

    async def test_bootstrap_exposes_catalog_and_flag(self):
        if not self.variant:
            self.skipTest("no tracked variant fixture")
        self.act_as(self.tech)
        await self._request()
        data = await get_model("MaintenanceRequest").kiosk_bootstrap()
        products = (data.get("catalogs") or {}).get("products") or []
        self.assertTrue(len(products) > 0)
        self.assertIn(self.variant.id, [c["id"] for c in products])

    async def test_patch_parts_create_lines(self):
        if not self.variant:
            self.skipTest("no tracked variant fixture")
        request = await self._request()
        Req = get_model("MaintenanceRequest")
        await Req.kiosk_sync(request.id, "v-parts", {
            "parts": [{"product_variant": self.variant.id, "quantity": 3.0}],
        })
        lines = await get_model("MaintenancePartLine").filter(request=request.id).all()
        self.assertEqual(len(lines), 1)
        self.assertAlmostEqual(lines[0].quantity, 3.0, places=2)
        self.assertIsNotNone(lines[0].uom_id, "UoM should be resolved server-side")

    async def test_parts_sync_idempotent(self):
        if not self.variant:
            self.skipTest("no tracked variant fixture")
        request = await self._request()
        Req = get_model("MaintenanceRequest")
        patch = {"parts": [{"product_variant": self.variant.id, "quantity": 1.0}]}
        await Req.kiosk_sync(request.id, "v-dup", patch)
        await Req.kiosk_sync(request.id, "v-dup", patch)  # replay
        lines = await get_model("MaintenancePartLine").filter(request=request.id).count()
        self.assertEqual(lines, 1, "a replayed visit must not double-create parts")

    async def test_patch_removes_part_line(self):
        if not self.variant:
            self.skipTest("no tracked variant fixture")
        request = await self._request()
        Req = get_model("MaintenanceRequest")
        PartLine = get_model("MaintenancePartLine")
        await Req.kiosk_sync(request.id, "v-add", {
            "parts": [{"product_variant": self.variant.id, "quantity": 2.0}],
        })
        line = await PartLine.filter(request=request.id).first()
        self.assertIsNotNone(line)

        # The `parts__removed` verb deletes the recorded line by id.
        await Req.kiosk_sync(request.id, "v-remove", {"parts__removed": [line.id]})
        self.assertEqual(await PartLine.filter(request=request.id).count(), 0)

    async def test_cannot_remove_consumed_part(self):
        if not (self.variant and self.stock_loc and self.done_stage):
            self.skipTest("missing fixtures")
        await get_model("TransferMove").record(
            product_variant=self.variant, quantity=5.0, dest_location=self.stock_loc,
            move_type="Receipt", origin="wb-parts-rm-test",
        )
        request = await self._request()
        Req = get_model("MaintenanceRequest")
        # Add + close so the part is consumed (move_done=True), then attempt removal.
        await Req.kiosk_sync(request.id, "v-close-rm", {
            "parts": [{"product_variant": self.variant.id, "quantity": 1.0}],
            "stage": self.done_stage.id,
        })
        line = await get_model("MaintenancePartLine").filter(request=request.id).first()
        self.assertTrue(line.move_done)
        with self.assertRaises(UserError):
            await Req.kiosk_sync(request.id, "v-rm-consumed", {"parts__removed": [line.id]})

    async def test_close_with_parts_consumes(self):
        if not (self.variant and self.stock_loc and self.done_stage):
            self.skipTest("missing fixtures")
        # Seed stock so consumption is observable.
        await get_model("TransferMove").record(
            product_variant=self.variant, quantity=5.0, dest_location=self.stock_loc,
            move_type="Receipt", origin="wb-parts-test",
        )
        request = await self._request()
        Req = get_model("MaintenanceRequest")
        # One patch: add a part AND close — the part must be created before the stage move
        # so the close consumes it.
        await Req.kiosk_sync(request.id, "v-close", {
            "parts": [{"product_variant": self.variant.id, "quantity": 2.0}],
            "stage": self.done_stage.id,
        })
        line = await get_model("MaintenancePartLine").filter(request=request.id).first()
        self.assertIsNotNone(line)
        self.assertTrue(line.move_done, "part added in the closing patch should be consumed")
