# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Manufacturing quality gate tests (operation binding).

Covers the work-order flow:
  - a control point bound to an operation generates a check when the work order starts
  - completing the work order returns the inspection wizard while a mandatory check is open
  - a mandatory Block check blocks completion on finalize
  - passing the check lets the work order complete

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module mrp_quality
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError, ValidationError
from fullfinity.engine.middleware import set_param


class TestWorkOrderGate(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        BomOperation = get_model("BomOperation")
        WorkCenter = get_model("WorkCenter")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")
        Currency = get_model("Currency")
        QualityControlPoint = get_model("QualityControlPoint")

        await set_param("mrp_use_quality", "true")

        self.currency = await Currency.filter(name="USD").first()
        if not self.currency:
            self.currency = await Currency.create(name="USD", symbol="$", rounding=0.01)
        self.company = await Company.create(name="MQ Co", currency=self.currency)

        self.warehouse = await Warehouse.create(name="MQ WH", code="MQ-WH", company=self.company)
        await self.warehouse.fetch_related("location_stock", "location_production")
        self.stock_location = self.warehouse.location_stock
        self.production_location = self.warehouse.location_production

        self.internal_tt = await TransferType.filter(warehouse=self.warehouse, direction="Internal").first()
        if not self.internal_tt:
            self.internal_tt = await TransferType.create(
                name="MQ Internal", code="MQ-INT", direction="Internal", move_type="Internal",
                warehouse=self.warehouse,
                default_source_location=self.stock_location,
                default_dest_location=self.production_location,
            )

        self.component = await Product.create(name="MQ Component", track_inventory=True, company=self.company)
        self.component_variant = await ProductVariant.filter(product=self.component, active=True).first()
        self.finished = await Product.create(name="MQ Finished", track_inventory=True, company=self.company)
        self.finished_variant = await ProductVariant.filter(product=self.finished, active=True).first()

        self.work_center = await WorkCenter.create(
            name="MQ Station", capacity=1.0, cost_per_hour=50.0, time_efficiency=100.0,
            company=self.company, currency=self.currency,
        )

        self.bom = await Bom.create(product=self.finished, quantity=1.0)
        await BomLine.create(bom=self.bom, component_variant=self.component_variant, quantity=1.0, sequence=10)
        self.operation = await BomOperation.create(
            bom=self.bom, name="Assemble", sequence=10, work_center=self.work_center,
            setup_time=1.0, duration_per_unit=1.0, cleanup_time=1.0,
        )

        await StockLevel.create(
            product_variant=self.component_variant, location=self.stock_location, quantity=100,
        )

        # Mandatory Block control point bound to the operation.
        self.point = await QualityControlPoint.create(
            name="Inspect Assemble",
            products=[["link", [self.finished.id]]],
            applies_to="Work Orders",
            operation=self.operation,
            check_type="Pass-Fail",
            frequency="Every",
            is_mandatory=True,
            gate_policy="Block",
        )

    async def _confirm_mo_get_wo(self, quantity=2.0):
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        mo = await ManufacturingOrder.create(
            product_variant=self.finished_variant, bom=self.bom, quantity=quantity,
            warehouse=self.warehouse, currency=self.currency,
        )
        await mo.action_confirm()
        wo = await WorkOrder.filter(manufacturing_order=mo.id, bom_operation=self.operation.id).first()
        return mo, wo

    async def test_check_generated_on_start(self):
        """Starting the work order spawns a To-Do check bound to it."""
        QualityCheck = get_model("QualityCheck")
        _, wo = await self._confirm_mo_get_wo()
        await wo.action_start()

        checks = await QualityCheck.filter(work_order=wo.id).all()
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0].state, "To Do")
        self.assertEqual(checks[0].control_point_id, self.point.id)

    async def test_gate_returns_wizard_on_done(self):
        """Completing with an open mandatory check returns the inspection wizard."""
        _, wo = await self._confirm_mo_get_wo()
        await wo.action_start()

        result = await wo.action_done()
        self.assertIsInstance(result, dict)
        self.assertEqual(result.get("type"), "wizard")
        self.assertEqual(result.get("model"), "QualityCheckWizard")
        self.assertTrue(result.get("ctx", {}).get("check_ids"))

    async def test_block_prevents_completion(self):
        """An unresolved mandatory Block check blocks completion on finalize."""
        _, wo = await self._confirm_mo_get_wo()
        await wo.action_start()
        await wo.action_done()  # returns wizard

        with self.assertRaises(UserError):
            await wo.with_ctx(quality_checks_done=True).action_done()

    async def test_pass_allows_completion(self):
        """Passing the check lets the work order complete."""
        QualityCheck = get_model("QualityCheck")
        WorkOrder = get_model("WorkOrder")
        _, wo = await self._confirm_mo_get_wo()
        await wo.action_start()
        await wo.action_done()  # returns wizard

        check = await QualityCheck.filter(work_order=wo.id, state="To Do").first()
        await check.action_pass()

        await wo.with_ctx(quality_checks_done=True).action_done()
        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(wo.state, "Done")

    async def test_work_order_scrap_sources_from_production(self):
        """A work-order check rests in no control location, so base Scrap refuses. The
        bridge sources it from the manufacturing order's production location — where
        work-in-progress actually sits — instead of a warehouse the unit was never in."""
        QualityCheck = get_model("QualityCheck")
        ScrapOrder = get_model("ScrapOrder")
        mo, wo = await self._confirm_mo_get_wo(quantity=1.0)
        await wo.action_start()

        check = await QualityCheck.filter(work_order=wo.id).first()
        self.assertIsNotNone(check)
        await check.action_fail()
        await check.update(disposition="Scrap")
        await check.action_apply_disposition()

        scrap = await ScrapOrder.filter(product_variant=self.finished_variant.id).first()
        self.assertIsNotNone(scrap)
        self.assertEqual(scrap.source_location_id, self.production_location.id)

    async def test_unbuild_needs_something_produced(self):
        """Unbuild takes a finished unit apart. Before anything is produced there is no
        such unit — say so and point at scrap rather than raising an empty unbuild."""
        QualityCheck = get_model("QualityCheck")
        UnbuildOrder = get_model("UnbuildOrder")
        mo, wo = await self._confirm_mo_get_wo(quantity=1.0)
        await wo.action_start()

        check = await QualityCheck.filter(work_order=wo.id).first()
        await check.action_fail()
        await check.update(disposition="Unbuild")

        with self.assertRaises(UserError) as caught:
            await check.action_apply_disposition()
        self.assertIn("not produced", str(caught.exception).lower())
        self.assertEqual(len(await UnbuildOrder.filter(manufacturing_order=mo.id).all()), 0)

    async def test_work_orders_binding_needs_an_operation(self):
        """A Work Orders point naming neither operation nor work center fires nowhere."""
        QualityControlPoint = get_model("QualityControlPoint")
        with self.assertRaises(ValidationError):
            await QualityControlPoint.create(
                name="Unbound work order point",
                applies_to="Work Orders",
                check_type="Pass-Fail",
                frequency="Every",
            )
