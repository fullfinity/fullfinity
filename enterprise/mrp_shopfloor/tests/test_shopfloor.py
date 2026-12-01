# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Shop-floor kiosk BFF tests.

The kiosk is pure UI over the existing work-order state machine, so these tests
assert the BFF reads the right shape and that its action wrappers drive the same
transitions the manual flow does (start/pause/resume/done, produce, scrap).

Run with:
    ./fullfinity-server -c config.yaml -db fullfinity test --module mrp_shopfloor
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model



class _ApiInvoker:
    """Invoke a transient BFF method the way /api/execute does — an in-memory
    instance passed positionally — so a cls-vs-self signature mismatch fails the
    test (a direct class-level call would silently tolerate a classmethod)."""

    def __init__(self, model_name):
        self._model_name = model_name

    def __getattr__(self, method):
        async def call(*args, **kwargs):
            model = get_model(self._model_name)
            instance = await model.new({})
            return await getattr(model, method)(instance, *args, **kwargs)
        return call


class TestShopfloor(TestCase):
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
        Location = get_model("Location")
        Company = get_model("Company")
        Currency = get_model("Currency")

        self.currency = await Currency.filter(name="USD").first()
        if not self.currency:
            self.currency = await Currency.create(name="USD", symbol="$", rounding=0.01)
        self.company = await Company.create(name="SF Co", currency=self.currency)

        self.warehouse = await Warehouse.create(name="SF WH", code="SF-WH", company=self.company)
        await self.warehouse.fetch_related("location_stock", "location_production")
        self.stock_location = self.warehouse.location_stock
        self.production_location = self.warehouse.location_production

        self.scrap_location = await Location.filter(is_scrap=True).first()
        if not self.scrap_location:
            self.scrap_location = await Location.create(
                name="SF Scrap", location_type="Disposal", is_scrap=True, warehouse=self.warehouse,
            )

        self.internal_tt = await TransferType.filter(warehouse=self.warehouse, direction="Internal").first()
        if not self.internal_tt:
            self.internal_tt = await TransferType.create(
                name="SF Internal", code="SF-INT", direction="Internal", move_type="Internal",
                warehouse=self.warehouse,
                default_source_location=self.stock_location,
                default_dest_location=self.production_location,
            )

        self.component = await Product.create(name="SF Component", track_inventory=True, company=self.company)
        self.component_variant = await ProductVariant.filter(product=self.component, active=True).first()
        self.finished = await Product.create(name="SF Finished", track_inventory=True, company=self.company)
        self.finished_variant = await ProductVariant.filter(product=self.finished, active=True).first()

        self.work_center = await WorkCenter.create(
            name="SF Station", capacity=1.0, cost_per_hour=50.0, time_efficiency=100.0,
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

        self.Shopfloor = _ApiInvoker("Shopfloor")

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

    async def test_instructions_snapshotted_onto_work_order(self):
        """The routing operation's worksheet is COPIED onto the work order at creation
        (not merely referenced), and the kiosk surfaces the order's own copy."""
        WorkOrder = get_model("WorkOrder")
        await self.operation.update(
            worksheet="<h3>Assemble</h3><ol><li>Fit the frame.</li></ol>",
        )
        _, wo = await self._confirm_mo_get_wo()

        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertIn("Assemble", wo.worksheet)

        rows = await self.Shopfloor.ui_work_orders(self.work_center.id)
        row = next(r for r in rows if r["id"] == wo.id)
        self.assertIn("Assemble", row["worksheet"])
        self.assertTrue(row["has_worksheet"])

    async def test_per_order_override(self):
        """A supervisor can edit ONE order's instructions without touching the BoM — the
        kiosk then shows the order's edited text, not the operation's."""
        WorkOrder = get_model("WorkOrder")
        await self.operation.update(worksheet="<p>Standard build</p>")
        _, wo = await self._confirm_mo_get_wo()

        await wo.update(worksheet="<p>RUSH: use the substitute bracket</p>")
        rows = await self.Shopfloor.ui_work_orders(self.work_center.id)
        row = next(r for r in rows if r["id"] == wo.id)
        self.assertIn("substitute bracket", row["worksheet"])
        # The operation is unchanged.
        op = await get_model("BomOperation").filter(id=self.operation.id).first()
        self.assertIn("Standard build", op.worksheet)

    async def test_instructions_survive_operation_delete(self):
        """Deleting the routing operation nulls the link (SET NULL) but the order keeps its
        snapshotted instructions — a completed order stays a truthful record."""
        WorkOrder = get_model("WorkOrder")
        BomOperation = get_model("BomOperation")
        await self.operation.update(worksheet="<p>Weld seam, then inspect.</p>")
        _, wo = await self._confirm_mo_get_wo()

        await BomOperation.delete([self.operation])
        # The operation is really gone, its FK on the work order is nulled (ON DELETE SET
        # NULL, now correctly reflected on the re-read instance), and the order keeps its
        # snapshotted instructions — the kiosk reads the work order's own copy.
        self.assertIsNone(await BomOperation.filter(id=self.operation.id).first())
        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertIsNone(wo.bom_operation_id)
        self.assertIn("Weld seam", wo.worksheet)  # snapshot intact

        rows = await self.Shopfloor.ui_work_orders(self.work_center.id)
        row = next(r for r in rows if r["id"] == wo.id)
        self.assertIn("Weld seam", row["worksheet"])

    async def test_document_snapshot_is_independent(self):
        """The worksheet document is snapshotted as the order's OWN attachment row over the
        same content-addressed file — a different row from the operation's, and it survives
        the operation (and its document) being deleted."""
        import base64
        WorkOrder = get_model("WorkOrder")
        BomOperation = get_model("BomOperation")
        Attachment = get_model("Attachment")

        b64 = base64.b64encode(b"%PDF-1.4 demo drawing").decode()
        await self.operation.update(worksheet_document=f"drawing.pdf;application/pdf;base64,{b64}")
        op = await BomOperation.filter(id=self.operation.id).first()
        op_att_id = op.worksheet_document

        _, wo = await self._confirm_mo_get_wo()
        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertIsNotNone(wo.worksheet_document)
        # A distinct attachment row, but the same underlying (content-addressed) file.
        self.assertNotEqual(wo.worksheet_document, op_att_id)
        op_att = await Attachment.filter(id=op_att_id).first()
        wo_att = await Attachment.filter(id=wo.worksheet_document).first()
        self.assertEqual(op_att.checksum, wo_att.checksum)

        # Delete the operation (which deletes its document row) — the order's copy survives.
        await BomOperation.delete([self.operation])
        wo_att = await Attachment.filter(id=wo.worksheet_document).first()
        self.assertIsNotNone(wo_att)
        rows = await self.Shopfloor.ui_work_orders(self.work_center.id)
        row = next(r for r in rows if r["id"] == wo.id)
        self.assertIsNotNone(row["worksheet_document"])
        self.assertTrue(row["has_worksheet"])

    async def test_work_centers_counts_open_work(self):
        """The chooser lists the work center with a count of its open work orders."""
        await self._confirm_mo_get_wo()
        centers = await self.Shopfloor.ui_work_centers()
        row = next((c for c in centers if c["id"] == self.work_center.id), None)
        self.assertIsNotNone(row)
        self.assertEqual(row["open_total"], 1)
        # A freshly confirmed MO leaves its first work order Pending (it becomes
        # Ready once any predecessor completes); the kiosk still surfaces it.
        self.assertEqual(row["pending"], 1)

    async def test_work_orders_shape(self):
        """The work-order list carries MO context and flags the final operation."""
        mo, wo = await self._confirm_mo_get_wo()
        rows = await self.Shopfloor.ui_work_orders(self.work_center.id)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], wo.id)
        self.assertEqual(row["state"], "Pending")
        self.assertEqual(row["mo_id"], mo.id)
        self.assertEqual(row["product"], "SF Finished")
        self.assertEqual(row["mo_quantity"], 2.0)
        self.assertTrue(row["is_last"])

    async def test_start_pause_resume_done(self):
        """The action wrappers drive the existing work-order state machine."""
        WorkOrder = get_model("WorkOrder")
        _, wo = await self._confirm_mo_get_wo()

        row = await self.Shopfloor.ui_start(wo.id)
        self.assertEqual(row["state"], "In Progress")
        self.assertTrue(row["is_working"])

        row = await self.Shopfloor.ui_pause(wo.id)
        self.assertEqual(row["state"], "Paused")
        self.assertFalse(row["is_working"])

        row = await self.Shopfloor.ui_resume(wo.id)
        self.assertEqual(row["state"], "In Progress")

        row = await self.Shopfloor.ui_done(wo.id)
        self.assertEqual(row["state"], "Done")
        fresh = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(fresh.state, "Done")

    async def test_an_operator_runs_the_card_end_to_end(self):
        """The kiosk as the role made for it: someone holding only Shop Floor Operator lists
        their work, starts it, records the production and finishes it. Every other test here
        runs as an administrator; the browser journey (tests/journeys) found a pure operator
        could not load the list (the routing operation), start (the time log) or produce
        (the component transfer)."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        operator = await self.role_user("mrp_shopfloor_operator_group")
        await operator.update(allowed_companies=[["link", [self.company.id]]], default_company=self.company.id)
        mo, wo = await self._confirm_mo_get_wo(quantity=2.0)

        async with self.act_as_role("mrp_shopfloor_operator_group"):
            rows = await self.Shopfloor.ui_work_orders(self.work_center.id)
            self.assertIn(wo.id, [r["id"] for r in rows])
            await self.Shopfloor.ui_start(wo.id)
            result = await self.Shopfloor.ui_produce(wo.id, quantity=2.0)
            self.assertTrue(result["ok"])
            if (await WorkOrder.filter(id=wo.id).first()).state != "Done":
                await self.Shopfloor.ui_done(wo.id)

        self.assertEqual((await WorkOrder.filter(id=wo.id).first()).state, "Done")
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.qty_produced, 2.0)
        logs = await get_model("WorkOrderTimeLog").filter(work_order=wo.id).all()
        self.assertTrue(logs, "starting the work logged no time")

    async def test_produce_completes_mo(self):
        """ui_produce runs the produce wizard: components consumed, MO finished."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        StockLevel = get_model("StockLevel")
        mo, wo = await self._confirm_mo_get_wo(quantity=2.0)
        await self.Shopfloor.ui_start(wo.id)

        result = await self.Shopfloor.ui_produce(wo.id, quantity=2.0)
        self.assertTrue(result["ok"])

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        self.assertEqual(mo.qty_produced, 2.0)

        finished_on_hand = await StockLevel.filter(
            product_variant=self.finished_variant, location=mo.dest_location,
        ).first()
        self.assertIsNotNone(finished_on_hand)
        self.assertEqual(finished_on_hand.quantity, 2.0)

    async def test_scrap_reduces_floor_stock(self):
        """ui_scrap defaults to the finished product and validates a scrap order
        against where finished goods are stored (never the empty production hand-off)."""
        StockLevel = get_model("StockLevel")
        ScrapOrder = get_model("ScrapOrder")
        mo, wo = await self._confirm_mo_get_wo()

        # Finished units live at the warehouse stock location (the MO dest).
        await StockLevel.create(
            product_variant=self.finished_variant, location=self.stock_location, quantity=5,
        )

        result = await self.Shopfloor.ui_scrap(wo.id, quantity=2.0)
        self.assertTrue(result["ok"])

        scrap = await ScrapOrder.filter(name=result["scrap"]).first()
        self.assertIsNotNone(scrap)
        self.assertEqual(scrap.state, "Done")
        self.assertEqual(scrap.product_variant_id, self.finished_variant.id)

        level = await StockLevel.filter(
            product_variant=self.finished_variant, location=self.stock_location,
        ).first()
        self.assertEqual(level.quantity, 3.0)

    async def test_produce_with_explicit_component_qty(self):
        """The common (untracked) case: the dialog sends a per-component consume qty;
        the components are consumed and the MO finishes."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        StockLevel = get_model("StockLevel")
        mo, wo = await self._confirm_mo_get_wo(quantity=2.0)
        await self.Shopfloor.ui_start(wo.id)

        result = await self.Shopfloor.ui_produce(
            wo.id, quantity=2.0,
            components=[{"variant_id": self.component_variant.id, "tracking": "None", "to_consume": 2.0}],
        )
        self.assertTrue(result["ok"])

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        self.assertEqual(mo.qty_produced, 2.0)
        # The component was consumed out of the stock location (started at 100).
        level = await StockLevel.filter(
            product_variant=self.component_variant, location=self.stock_location,
        ).first()
        self.assertEqual(level.quantity, 98.0)

    # =========================================================================
    # Serial-tracked component consumption (component picker) + scrap targets
    # =========================================================================

    async def _serial_scenario(self, quantity=2.0):
        """A finished product whose BoM consumes a serial-tracked component, with that
        component's serials stocked and reserved. Returns (mo, last_wo, variant, lots)."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        BomOperation = get_model("BomOperation")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")

        serial_comp = await Product.create(
            name="SF Serial Part", track_inventory=True, tracking="Serial", company=self.company,
        )
        serial_variant = await ProductVariant.filter(product=serial_comp, active=True).first()
        finished2 = await Product.create(name="SF Serial Finished", track_inventory=True, company=self.company)
        finished2_variant = await ProductVariant.filter(product=finished2, active=True).first()

        bom2 = await Bom.create(product=finished2, quantity=1.0)
        await BomLine.create(bom=bom2, component_variant=serial_variant, quantity=1.0, sequence=10)
        await BomOperation.create(
            bom=bom2, name="Assemble", sequence=10, work_center=self.work_center,
            setup_time=1.0, duration_per_unit=1.0, cleanup_time=1.0,
        )

        lots = []
        for i in range(int(quantity)):
            lot = await Lot.create(name=f"SF-SN-{i}", product=serial_comp, lot_type="Serial")
            await StockLevel.create(
                product_variant=serial_variant, location=self.stock_location, quantity=1, lot=lot,
            )
            lots.append(lot)

        mo = await ManufacturingOrder.create(
            product_variant=finished2_variant, bom=bom2, quantity=quantity,
            warehouse=self.warehouse, currency=self.currency,
        )
        await mo.action_confirm()
        wo = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence DESC").first()
        return mo, wo, serial_variant, lots

    async def test_produce_plan_offers_serial_pickers(self):
        """ui_produce_plan surfaces each serial-tracked component with its in-stock
        serials to pick and the ones already reserved (pre-selected in the UI)."""
        mo, wo, variant, lots = await self._serial_scenario(2.0)
        plan = await self.Shopfloor.ui_produce_plan(wo.id)
        self.assertEqual(plan["remaining"], 2.0)
        comp = next((c for c in plan["components"] if c["tracking"] == "Serial"), None)
        self.assertIsNotNone(comp)
        self.assertEqual(comp["demand"], 2.0)
        self.assertEqual(len(comp["options"]), 2)   # two serials on hand to pick
        self.assertEqual(len(comp["reserved"]), 2)  # both reserved → pre-selected

    async def test_produce_with_picked_serials_completes(self):
        """Producing with operator-picked component serials consumes exactly those
        serials and finishes the MO."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        StockLevel = get_model("StockLevel")
        mo, wo, variant, lots = await self._serial_scenario(2.0)
        await self.Shopfloor.ui_start(wo.id)

        result = await self.Shopfloor.ui_produce(
            wo.id, quantity=2.0,
            components=[{"variant_id": variant.id, "tracking": "Serial",
                         "serials": [lots[0].id, lots[1].id]}],
        )
        self.assertTrue(result["ok"])

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")
        self.assertEqual(mo.qty_produced, 2.0)

        # Both picked serials were consumed out of stock.
        for lot in lots:
            level = await StockLevel.filter(
                product_variant=variant.id, location=self.stock_location, lot=lot.id,
            ).first()
            self.assertTrue(level is None or level.quantity == 0)

    async def test_scrap_options_lists_finished_and_components(self):
        """ui_scrap_options offers the finished product and every component, each with
        the location it scraps from — components carry their pickable serials."""
        mo, wo, variant, lots = await self._serial_scenario(2.0)
        opts = await self.Shopfloor.ui_scrap_options(wo.id)
        kinds = {tg["kind"] for tg in opts["targets"]}
        self.assertIn("Finished product", kinds)
        self.assertIn("Component", kinds)
        comp = next(tg for tg in opts["targets"] if tg["kind"] == "Component")
        self.assertEqual(comp["tracking"], "Serial")
        self.assertEqual(comp["location_id"], self.stock_location.id)
        self.assertEqual(len(comp["options"]), 2)

    async def test_scrap_component_serial_from_stock(self):
        """Scrapping a serial component removes that serial from the stock location.
        (The MO's own reserved serials can't be scrapped — the engine guards that — so
        the operator scraps a spare, unreserved serial off the shelf.)"""
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")
        ScrapOrder = get_model("ScrapOrder")
        mo, wo, variant, lots = await self._serial_scenario(2.0)

        # A spare serial on the shelf, not reserved for this MO.
        await variant.fetch_related("product")
        spare = await Lot.create(name="SF-SN-SPARE", product=variant.product, lot_type="Serial")
        await StockLevel.create(
            product_variant=variant.id, location=self.stock_location, quantity=1, lot=spare,
        )

        result = await self.Shopfloor.ui_scrap(
            wo.id, variant_id=variant.id, quantity=1.0,
            lot_id=spare.id, location_id=self.stock_location.id,
        )
        self.assertTrue(result["ok"])
        scrap = await ScrapOrder.filter(name=result["scrap"]).first()
        self.assertEqual(scrap.state, "Done")
        self.assertEqual(scrap.product_variant_id, variant.id)

        level = await StockLevel.filter(
            product_variant=variant.id, location=self.stock_location, lot=spare.id,
        ).first()
        self.assertTrue(level is None or level.quantity == 0)

    async def test_last_station_done_before_produce_stays_on_the_floor(self):
        """Done on the final station does not produce anything. The card used to vanish with
        it, leaving the order unproduced and unreachable from the kiosk; it now stays, with
        Produce, until the order is produced."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo, wo = await self._confirm_mo_get_wo(quantity=2.0)
        await self.Shopfloor.ui_start(wo.id)
        await self.Shopfloor.ui_done(wo.id)

        rows = await self.Shopfloor.ui_work_orders(self.work_center.id)
        row = next((r for r in rows if r["id"] == wo.id), None)
        self.assertIsNotNone(row, "the finished last station must stay listed until produced")
        self.assertEqual(row["state"], "Done")
        self.assertTrue(row["is_last"])

        result = await self.Shopfloor.ui_produce(wo.id, quantity=2.0)
        self.assertTrue(result["ok"])
        self.assertEqual((await ManufacturingOrder.filter(id=mo.id).first()).state, "Done")
        rows = await self.Shopfloor.ui_work_orders(self.work_center.id)
        self.assertFalse(any(r["id"] == wo.id for r in rows))
