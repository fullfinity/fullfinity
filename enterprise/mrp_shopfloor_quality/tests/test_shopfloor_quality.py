# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Shop-floor quality-gate bridge tests.

The base kiosk swallows the inspection action `WorkOrder.action_done` returns, so completing
a work order with open mandatory checks silently no-ops. This bridge makes the kiosk report
`needs_inspection`, drive each check via `ui_check_*`, and only then complete. These tests
assert that end-to-end contract.

Run with:
    ./fullfinity-server -c config.yaml -db fullfinity test --module mrp_shopfloor_quality
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param


class _ApiInvoker:
    """Invoke a transient BFF method the way /api/execute does — an in-memory instance passed
    positionally — so a cls-vs-self signature mismatch fails the test."""

    def __init__(self, model_name):
        self._model_name = model_name

    def __getattr__(self, method):
        async def call(*args, **kwargs):
            model = get_model(self._model_name)
            instance = await model.new({})
            return await getattr(model, method)(instance, *args, **kwargs)
        return call


class TestShopfloorQuality(TestCase):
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
        self.company = await Company.create(name="SQ Co", currency=self.currency)

        self.warehouse = await Warehouse.create(name="SQ WH", code="SQ-WH", company=self.company)
        await self.warehouse.fetch_related("location_stock", "location_production")
        self.stock_location = self.warehouse.location_stock
        self.production_location = self.warehouse.location_production

        self.internal_tt = await TransferType.filter(warehouse=self.warehouse, direction="Internal").first()
        if not self.internal_tt:
            self.internal_tt = await TransferType.create(
                name="SQ Internal", code="SQ-INT", direction="Internal", move_type="Internal",
                warehouse=self.warehouse,
                default_source_location=self.stock_location,
                default_dest_location=self.production_location,
            )

        self.component = await Product.create(name="SQ Component", track_inventory=True, company=self.company)
        self.component_variant = await ProductVariant.filter(product=self.component, active=True).first()
        self.finished = await Product.create(name="SQ Finished", track_inventory=True, company=self.company)
        self.finished_variant = await ProductVariant.filter(product=self.finished, active=True).first()

        self.work_center = await WorkCenter.create(
            name="SQ Station", capacity=1.0, cost_per_hour=50.0, time_efficiency=100.0,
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

        # Mandatory Block Pass-Fail control point bound to the operation. `applies_to` is
        # what arms the manufacturing binding — naming an operation is not enough, since
        # generation matches on the declared mode (QualityControlPoint.matches_binding).
        self.point = await QualityControlPoint.create(
            name="Inspect Assemble",
            applies_to="Work Orders",
            products=[["link", [self.finished.id]]],
            operation=self.operation,
            check_type="Pass-Fail",
            frequency="Every",
            is_mandatory=True,
            gate_policy="Block",
        )

        self.Shopfloor = _ApiInvoker("Shopfloor")

    async def _started_wo(self, quantity=2.0):
        """Confirm an MO, then start its work order through the kiosk (which generates the
        quality check the same way the manual start does)."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        mo = await ManufacturingOrder.create(
            product_variant=self.finished_variant, bom=self.bom, quantity=quantity,
            warehouse=self.warehouse, currency=self.currency,
        )
        await mo.action_confirm()
        wo = await WorkOrder.filter(manufacturing_order=mo.id, bom_operation=self.operation.id).first()
        await self.Shopfloor.ui_start(wo.id)
        return mo, wo

    async def test_card_flags_open_check(self):
        """The work-order row carries an open-check count once a check is generated."""
        _, wo = await self._started_wo()
        rows = await self.Shopfloor.ui_work_orders(self.work_center.id)
        row = next(r for r in rows if r["id"] == wo.id)
        self.assertEqual(row["quality_open"], 1)
        self.assertEqual(row["quality_total"], 1)

    async def test_done_reports_needs_inspection(self):
        """Completing with an open mandatory check returns the inspection payload, and the
        work order is NOT completed (the base kiosk would have silently no-op'd)."""
        WorkOrder = get_model("WorkOrder")
        _, wo = await self._started_wo()
        result = await self.Shopfloor.ui_done(wo.id)
        self.assertTrue(result.get("needs_inspection"))
        self.assertEqual(len(result.get("checks") or []), 1)
        self.assertEqual(result["checks"][0]["check_type"], "Pass-Fail")

        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertNotEqual(wo.state, "Done")

    async def test_pass_then_complete(self):
        """Passing the check clears the gate; the next ui_done completes the work order."""
        WorkOrder = get_model("WorkOrder")
        _, wo = await self._started_wo()
        result = await self.Shopfloor.ui_done(wo.id)
        check_id = result["checks"][0]["id"]

        fresh = await self.Shopfloor.ui_check_pass(check_id)
        self.assertEqual(fresh["state"], "Pass")

        done = await self.Shopfloor.ui_done(wo.id)
        self.assertFalse(done.get("needs_inspection"))
        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(wo.state, "Done")

    async def test_fail_blocks_until_override(self):
        """A failed mandatory Block check keeps the gate closed until it's overridden."""
        WorkOrder = get_model("WorkOrder")
        _, wo = await self._started_wo()
        result = await self.Shopfloor.ui_done(wo.id)
        check_id = result["checks"][0]["id"]

        fresh = await self.Shopfloor.ui_check_fail(check_id, note="Cracked frame")
        self.assertEqual(fresh["state"], "Fail")
        self.assertTrue(fresh["blocks_release"])

        # Still gated — a failed Block check re-opens inspection rather than completing.
        gated = await self.Shopfloor.ui_done(wo.id)
        self.assertTrue(gated.get("needs_inspection"))
        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertNotEqual(wo.state, "Done")

        overridden = await self.Shopfloor.ui_check_override(check_id, reason="Deviation approved by QA")
        self.assertTrue(overridden["overridden"])
        self.assertFalse(overridden["blocks_release"])

        done = await self.Shopfloor.ui_done(wo.id)
        self.assertFalse(done.get("needs_inspection"))
        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(wo.state, "Done")

    async def test_overridden_check_cannot_be_restamped(self):
        """An overridden check is decided: re-recording a result on it is refused.

        `state` stays writable for the rework/disposition flow, so nothing at the model level
        stops a Pass landing on top of a released failure — which would leave the record
        claiming Pass while the override reason and the alert say it failed."""
        from fullfinity.engine.base import UserError

        _, wo = await self._started_wo()
        result = await self.Shopfloor.ui_done(wo.id)
        check_id = result["checks"][0]["id"]

        await self.Shopfloor.ui_check_fail(check_id, note="Cracked frame")
        await self.Shopfloor.ui_check_override(check_id, reason="Deviation approved by QA")

        for call in (
            lambda: self.Shopfloor.ui_check_pass(check_id),
            lambda: self.Shopfloor.ui_check_fail(check_id),
            lambda: self.Shopfloor.ui_check_ack(check_id),
        ):
            with self.assertRaises(UserError):
                await call()

        # The released failure is still exactly what the record says.
        QC = get_model("QualityCheck")
        check = await QC.filter(id=check_id).first()
        self.assertEqual(check.state, "Fail")
        self.assertTrue(check.overridden)

    async def test_measure_evaluates_against_tolerance(self):
        """A Measure check auto-evaluates Pass/Fail from the entered value."""
        QualityControlPoint = get_model("QualityControlPoint")
        # Swap the control point to a Measure with a tolerance window.
        await self.point.update(check_type="Measure", tolerance_min=5.0, tolerance_max=10.0)
        _, wo = await self._started_wo()
        result = await self.Shopfloor.ui_done(wo.id)
        check_id = result["checks"][0]["id"]

        out_of_tol = await self.Shopfloor.ui_check_measure(check_id, 12.0)
        self.assertEqual(out_of_tol["state"], "Fail")

        in_tol = await self.Shopfloor.ui_check_measure(check_id, 7.0)
        self.assertEqual(in_tol["state"], "Pass")

    async def test_disabled_gate_completes_directly(self):
        """With the quality feature off, the kiosk completes without any inspection."""
        WorkOrder = get_model("WorkOrder")
        await set_param("mrp_use_quality", "false")
        _, wo = await self._started_wo()
        done = await self.Shopfloor.ui_done(wo.id)
        self.assertFalse(done.get("needs_inspection"))
        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(wo.state, "Done")
