# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Barcode picking BFF tests — the resolve+act scan seam.

The app is pure UI over the existing transfer machinery, so these tests assert that a
scan books onto the right line, captures lots, rejects junk, and that validation still
drives the real `Transfer.action_validate`. Enterprise gating is licensed in-process by
the test runner, so the BFF is callable here.

Run with:
    ./fullfinity-server -c config.yaml -db fullfinity test --module barcode_picking
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class _ApiInvoker:
    """Invoke a transient BFF method the way /api/execute does — an in-memory instance
    passed positionally — so a cls-vs-self signature mismatch fails the test."""

    def __init__(self, model_name):
        self._model_name = model_name

    def __getattr__(self, method):
        async def call(*args, **kwargs):
            model = get_model(self._model_name)
            instance = await model.new({})
            return await getattr(model, method)(instance, *args, **kwargs)

        return call


class BarcodePickingTestBase(TestCase):
    async def setUp(self):
        self.bp = _ApiInvoker("BarcodePicking")
        self.warehouse = await get_model("Warehouse").filter().first()
        self.receipt_type = await get_model("TransferType").filter(move_type__eq="Receipt").first()
        self.supplier_location = await get_model("Location").filter(location_type__eq="Supplier").first()
        if self.warehouse:
            await self.warehouse.fetch_related("location_stock", "location_input")
            self.dest_location = self.warehouse.location_input or self.warehouse.location_stock

    async def _transfer_with_line(self, barcode="20250001", tracking="None", planned=5):
        if not (self.warehouse and self.receipt_type and self.supplier_location):
            self.skipTest("missing warehouse / receipt type / supplier location fixture")
        product = await get_model("Product").create(
            name=f"Scan {barcode}", track_inventory=True, tracking=tracking
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        await variant.update(barcode=barcode)
        transfer = await get_model("Transfer").create(
            transfer_type=self.receipt_type.id,
            warehouse=self.warehouse.id,
            source_location=self.supplier_location.id,
            dest_location=self.dest_location.id,
        )
        # Demand is a TransferPlan; action_confirm explodes it into a TransferLine and
        # a receipt confirms straight to Ready (nothing to reserve).
        await get_model("TransferPlan").create(
            transfer=transfer.id, product_variant=variant.id, quantity=planned
        )
        await transfer.action_confirm()
        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        line = await get_model("TransferLine").filter(transfer=transfer.id).first()
        return transfer, variant, line


class TestScanBooking(BarcodePickingTestBase):
    async def test_scan_books_one_unit(self):
        transfer, variant, line = await self._transfer_with_line(barcode="20250001")
        res = await self.bp.scan(transfer.id, "20250001")
        self.assertTrue(res["ok"], res.get("message"))
        self.assertEqual(res["line"]["done_qty"], 1)
        self.assertIsNone(res["next_expect"])
        # A second scan increments.
        res2 = await self.bp.scan(transfer.id, "20250001")
        self.assertEqual(res2["line"]["done_qty"], 2)

    async def test_unknown_barcode_rejected(self):
        transfer, _, _ = await self._transfer_with_line(barcode="20250002")
        res = await self.bp.scan(transfer.id, "NOPE-NOT-A-CODE")
        self.assertFalse(res["ok"])
        self.assertEqual(res["sound"], "error")

    async def test_product_not_on_transfer_rejected(self):
        transfer, _, _ = await self._transfer_with_line(barcode="20250003")
        # A different product that resolves but isn't on this transfer.
        other = await get_model("Product").create(name="Other", track_inventory=True)
        ov = await get_model("ProductVariant").filter(product=other.id).first()
        await ov.update(barcode="99999999")
        res = await self.bp.scan(transfer.id, "99999999")
        self.assertFalse(res["ok"])


class TestLotCapture(BarcodePickingTestBase):
    async def test_tracked_product_asks_for_lot_then_captures(self):
        transfer, variant, line = await self._transfer_with_line(barcode="20250010", tracking="Lot")
        res = await self.bp.scan(transfer.id, "20250010")
        self.assertTrue(res["ok"], res.get("message"))
        self.assertEqual(res["next_expect"], "lot")
        self.assertEqual(res["pending_qty"], 1)
        # Booking was deferred until the lot is known.
        self.assertEqual(res["line"]["done_qty"], 0)

        res2 = await self.bp.scan(
            transfer.id, "LOT-A", expect="lot", active_line_id=line.id, qty=res["pending_qty"]
        )
        self.assertTrue(res2["ok"], res2.get("message"))
        self.assertEqual(res2["line"]["lot"], "LOT-A")
        self.assertEqual(res2["line"]["done_qty"], 1)


class TestSerial(BarcodePickingTestBase):
    async def test_duplicate_serial_rejected(self):
        transfer, variant, line = await self._transfer_with_line(barcode="20260070", tracking="Serial", planned=1)
        r0 = await self.bp.scan(transfer.id, "20260070")
        self.assertEqual(r0["next_expect"], "lot")
        r1 = await self.bp.scan(transfer.id, "SN-1", expect="lot", active_line_id=line.id, qty=r0["pending_qty"])
        self.assertTrue(r1["ok"], r1.get("message"))
        self.assertEqual(r1["line"]["done_qty"], 1)
        # The same serial cannot be received again on this transfer.
        r2 = await self.bp.scan(transfer.id, "SN-1", expect="lot", active_line_id=line.id, qty=1)
        self.assertFalse(r2["ok"])


class TestUiAndValidate(BarcodePickingTestBase):
    async def test_ui_transfer_shape(self):
        transfer, _, _ = await self._transfer_with_line(barcode="20250020")
        data = await self.bp.ui_transfer(transfer.id)
        self.assertEqual(data["id"], transfer.id)
        self.assertIn("scan", data)
        self.assertEqual(len(data["lines"]), 1)
        self.assertIn("progress", data)
        # The line must carry a real product label (regression: get_display_name()
        # returns None, so the name must be read off the field, not its return value).
        self.assertTrue(data["lines"][0]["product"])

    async def test_scan_then_validate_marks_done(self):
        transfer, variant, line = await self._transfer_with_line(barcode="20250021", planned=2)
        await self.bp.scan(transfer.id, "20250021")
        await self.bp.scan(transfer.id, "20250021")
        result = await self.bp.ui_validate(transfer.id)
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "Done")

    async def test_a_picker_validates_a_receipt(self):
        """The Picker role is the scanner's own: scanning a receipt and validating it must
        work for someone who holds nothing else. (Validation read the putaway rules as the
        picker, who cannot see them, so a pure picker could not receive anything.)"""
        transfer, variant, line = await self._transfer_with_line(barcode="20250023", planned=2)
        async with self.act_as_role("barcode_picking_operator_group"):
            await self.bp.scan(transfer.id, "20250023")
            await self.bp.scan(transfer.id, "20250023")
            result = await self.bp.ui_validate(transfer.id)
        self.assertTrue(result["ok"])
        self.assertEqual(result["state"], "Done")

    async def test_a_picker_validates_a_delivery(self):
        """...and ship: a delivery reserves stock and draws it down, all as the picker."""
        delivery_type = await get_model("TransferType").filter(move_type="Delivery").first()
        customer = await get_model("Location").filter(location_type="Customer").first()
        if not (self.warehouse and delivery_type and customer):
            self.skipTest("missing warehouse / delivery type / customer location fixture")
        await self.warehouse.fetch_related("location_stock")
        stock = self.warehouse.location_stock
        product = await get_model("Product").create(name="Scan 20250024", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        await variant.update(barcode="20250024")
        await get_model("StockLevel").create(product_variant=variant.id, location=stock.id, quantity=5)
        transfer = await get_model("Transfer").create(
            transfer_type=delivery_type.id, warehouse=self.warehouse.id,
            source_location=stock.id, dest_location=customer.id,
        )
        await get_model("TransferPlan").create(transfer=transfer.id, product_variant=variant.id, quantity=2)
        await transfer.action_confirm()

        async with self.act_as_role("barcode_picking_operator_group"):
            await self.bp.scan(transfer.id, "20250024")
            await self.bp.scan(transfer.id, "20250024")
            result = await self.bp.ui_validate(transfer.id)
        self.assertEqual(result["state"], "Done")
        level = await get_model("StockLevel").filter(product_variant=variant.id, location=stock.id).first()
        self.assertAlmostEqual(level.quantity, 3.0, places=2)

    async def test_validate_stopped_by_a_step_is_not_reported_as_done(self):
        """When validation answers with a screen the scanner has no answer for, the scanner
        must not say "Transfer validated". (A quality inspection has its own screen once the
        quality bridge is installed — see barcode_picking_quality.)"""
        from fullfinity.engine.base import UserError

        transfer, variant, line = await self._transfer_with_line(barcode="20250022", planned=1)
        await self.bp.scan(transfer.id, "20250022")
        Transfer = get_model("Transfer")
        original = Transfer.action_validate

        async def gated(self_):
            return {"type": "wizard", "model": "SomeOtherWizard", "title": "Some Step"}

        Transfer.action_validate = gated
        try:
            with self.assertRaises(UserError):
                await self.bp.ui_validate(transfer.id)
        finally:
            Transfer.action_validate = original
        self.assertNotEqual((await Transfer.filter(id=transfer.id).first()).state, "Done")


class TestFindTransfer(BarcodePickingTestBase):
    async def test_find_scannable_transfer_by_reference(self):
        transfer, _, _ = await self._transfer_with_line(barcode="20250050")
        res = await self.bp.find_transfer(transfer.name)
        self.assertTrue(res["ok"], res.get("message"))
        self.assertEqual(res["id"], transfer.id)

    async def test_find_unknown_reference(self):
        res = await self.bp.find_transfer("NOPE-99999")
        self.assertFalse(res["ok"])

    async def test_find_non_scannable_transfer(self):
        # A brand-new (Draft) transfer isn't scannable — clear reason, not opened.
        if not (self.warehouse and self.receipt_type):
            self.skipTest("missing fixture")
        draft = await get_model("Transfer").create(transfer_type=self.receipt_type.id, warehouse=self.warehouse.id)
        res = await self.bp.find_transfer(draft.name)
        self.assertFalse(res["ok"])
        self.assertIn("Draft", res["message"])


class TestPackageMove(BarcodePickingTestBase):
    async def test_move_whole_package_books_contents(self):
        transfer, variant, line = await self._transfer_with_line(barcode="20250030", planned=8)
        # A package holding 8 of the variant; scanning it moves the whole thing.
        package = await get_model("Package").create(name="PKG-MOVE-1")
        await get_model("StockLevel").create(
            product_variant=variant.id, location=self.dest_location.id, quantity=8, package=package.id
        )
        res = await self.bp.scan(transfer.id, "PKG-MOVE-1")
        self.assertTrue(res["ok"], res.get("message"))
        # The whole package's 8 units are booked onto the line, carrying the source
        # package — assert the persisted DB state (the real outcome).
        moved = await get_model("TransferLine").filter(id=line.id).first()
        self.assertEqual(moved.done_qty, 8)
        self.assertEqual(moved.source_package_id, package.id)

    async def test_package_with_nothing_matching_is_rejected(self):
        transfer, _, _ = await self._transfer_with_line(barcode="20250031", planned=2)
        empty = await get_model("Package").create(name="PKG-EMPTY-1")
        res = await self.bp.scan(transfer.id, "PKG-EMPTY-1")
        self.assertFalse(res["ok"])


class TestPackFlow(BarcodePickingTestBase):
    async def test_pack_into_package_and_close(self):
        transfer, variant, line = await self._transfer_with_line(barcode="20250040", planned=3)
        # Turn this transfer type into a pack flow.
        await transfer.fetch_related("transfer_type")
        await transfer.transfer_type.update(require_package=True)

        # A product scan first asks for a package to pack into.
        r0 = await self.bp.scan(transfer.id, "20250040")
        self.assertTrue(r0["ok"], r0.get("message"))
        self.assertEqual(r0["next_expect"], "package")

        # Open a result package from a blank SSCC label.
        r1 = await self.bp.scan(transfer.id, "SSCC-BOX-1", expect="package")
        self.assertTrue(r1["ok"], r1.get("message"))
        pkg_id = r1["active_package_id"]
        self.assertIsNotNone(pkg_id)

        # Now the product books into that package.
        r2 = await self.bp.scan(transfer.id, "20250040", active_package_id=pkg_id)
        self.assertTrue(r2["ok"], r2.get("message"))
        self.assertEqual(r2["line"]["done_qty"], 1)
        self.assertEqual(r2["line"]["package"], "SSCC-BOX-1")

        # Close the package → a print directive for the package/SSCC label.
        close = await self.bp.ui_close_package(transfer.id, pkg_id)
        self.assertTrue(close["ok"])
        self.assertIn("print", close)
        self.assertEqual(close["print"]["model"], "Package")

    async def test_close_package_nests_into_pallet(self):
        transfer, variant, line = await self._transfer_with_line(barcode="20250041", planned=1)
        await transfer.fetch_related("transfer_type")
        await transfer.transfer_type.update(require_package=True)
        r1 = await self.bp.scan(transfer.id, "SSCC-BOX-2", expect="package")
        pkg_id = r1["active_package_id"]
        await self.bp.ui_close_package(transfer.id, pkg_id, nest_into="PALLET-9")
        pkg = await get_model("Package").filter(id=pkg_id).first()
        await pkg.fetch_related("parent_package")
        self.assertIsNotNone(pkg.parent_package)
        self.assertEqual(pkg.parent_package.name, "PALLET-9")


class TestBatchPicking(BarcodePickingTestBase):
    async def _batch_with_line(self, barcode="20260050", planned=3):
        transfer, variant, line = await self._transfer_with_line(barcode=barcode, planned=planned)
        batch = await get_model("PickingBatch").create(
            warehouse=self.warehouse.id, transfer_type=self.receipt_type.id, state="In Progress"
        )
        await get_model("BatchPickLine").create(
            batch=batch.id,
            transfer=transfer.id,
            transfer_line=line.id,
            product_variant=variant.id,
            planned_qty=planned,
            pick_sequence=1,
            state="Pending",
        )
        return batch, variant, line

    async def test_ui_batch_lists_pick_lines(self):
        batch, _, _ = await self._batch_with_line(barcode="20260051")
        data = await self.bp.ui_batch(batch.id)
        self.assertEqual(len(data["pick_list"]), 1)
        self.assertEqual(data["progress"]["remaining"], 1)

    async def test_scan_picks_matching_line_in_full(self):
        batch, _, _ = await self._batch_with_line(barcode="20260052", planned=3)
        res = await self.bp.batch_scan(batch.id, "20260052")
        self.assertTrue(res["ok"], res.get("message"))
        self.assertTrue(res["complete"])  # the only line is now picked
        picked = await get_model("BatchPickLine").filter(batch=batch.id).first()
        self.assertEqual(picked.state, "Done")
        self.assertEqual(picked.done_qty, 3)

    async def test_scan_product_not_in_batch_rejected(self):
        batch, _, _ = await self._batch_with_line(barcode="20260053")
        other = await get_model("Product").create(name="Not In Batch", track_inventory=True)
        ov = await get_model("ProductVariant").filter(product=other.id).first()
        await ov.update(barcode="20269999")
        res = await self.bp.batch_scan(batch.id, "20269999")
        self.assertFalse(res["ok"])

    async def test_skip_marks_line_done_zero(self):
        batch, _, _ = await self._batch_with_line(barcode="20260054", planned=2)
        pick_line = await get_model("BatchPickLine").filter(batch=batch.id).first()
        res = await self.bp.batch_skip(batch.id, pick_line.id)
        self.assertTrue(res["ok"])
        skipped = await get_model("BatchPickLine").filter(id=pick_line.id).first()
        self.assertEqual(skipped.state, "Done")
        self.assertEqual(skipped.done_qty, 0)

    async def test_batch_not_in_progress_rejects_scan(self):
        transfer, variant, line = await self._transfer_with_line(barcode="20260055")
        batch = await get_model("PickingBatch").create(
            warehouse=self.warehouse.id, transfer_type=self.receipt_type.id, state="Draft"
        )
        res = await self.bp.batch_scan(batch.id, "20260055")
        self.assertFalse(res["ok"])


class TestInventoryCount(BarcodePickingTestBase):
    async def _count_with_line(self, barcode="20270060", expected=5, state="In Progress"):
        if not self.warehouse:
            self.skipTest("missing warehouse fixture")
        await self.warehouse.fetch_related("location_stock")
        company = await get_model("Company").filter().first()
        product = await get_model("Product").create(name=f"Count {barcode}", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        await variant.update(barcode=barcode)
        count = await get_model("InventoryCount").create(
            name=f"Count {barcode}",
            company=company.id,
            location=self.warehouse.location_stock.id,
            count_type="Partial",
            state=state,
        )
        line = await get_model("InventoryCountLine").create(
            inventory_count=count.id, product_variant=variant.id, expected_qty=expected, counted_qty=0
        )
        return count, variant, line

    async def test_scan_increments_counted_qty(self):
        count, _, _ = await self._count_with_line(barcode="20270061", expected=5)
        r1 = await self.bp.count_scan(count.id, "20270061")
        self.assertTrue(r1["ok"], r1.get("message"))
        self.assertEqual(r1["line"]["counted_qty"], 1)
        r2 = await self.bp.count_scan(count.id, "20270061")
        self.assertEqual(r2["line"]["counted_qty"], 2)

    async def test_unexpected_product_added_as_line(self):
        count, _, _ = await self._count_with_line(barcode="20270062")
        other = await get_model("Product").create(name="Unexpected", track_inventory=True)
        ov = await get_model("ProductVariant").filter(product=other.id).first()
        await ov.update(barcode="20270099")
        res = await self.bp.count_scan(count.id, "20270099")
        self.assertTrue(res["ok"], res.get("message"))
        self.assertEqual(res["line"]["counted_qty"], 1)
        self.assertEqual(res["line"]["expected_qty"], 0)

    async def test_progress_counts_lines_someone_counted(self):
        """A sheet pre-filled with current stock starts every line above zero; progress
        counts the lines someone has counted, not the ones that hold a quantity."""
        count, _, line = await self._count_with_line(barcode="20270064", expected=5)
        # Pre-filled as Start does it: the expected figure given alongside, so not a count.
        await line.update(counted_qty=5, expected_qty=5)
        opened = await self.bp.ui_count(count.id)
        self.assertEqual(opened["progress"]["lines_counted"], 0)
        res = await self.bp.count_scan(count.id, "20270064")
        self.assertTrue(res["ok"], res.get("message"))
        self.assertEqual(res["progress"]["lines_counted"], 1)

    async def test_count_not_in_progress_rejected(self):
        count, _, _ = await self._count_with_line(barcode="20270063", state="Draft")
        res = await self.bp.count_scan(count.id, "20270063")
        self.assertFalse(res["ok"])


class TestCycleCountByScan(BarcodePickingTestBase):
    """A cycle count on the scanner: scan the bin, then what is in it, counted blind."""

    async def _cycle_count(self, barcode):
        if not self.warehouse:
            self.skipTest("missing warehouse fixture")
        await self.warehouse.fetch_related("location_stock")
        Location = get_model("Location")
        self.bin = (await Location.create(
            name=f"Bin {barcode}", parent=self.warehouse.location_stock.id,
            location_type="Storage", barcode=f"LOC{barcode}",
        ))[0]
        product = await get_model("Product").create(name=f"Cycle {barcode}", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        await variant.update(barcode=barcode)
        supplier = await Location.filter(location_type="Supplier").first()
        await get_model("TransferMove").record(
            product_variant=variant, quantity=4, source_location=supplier,
            dest_location=self.bin, move_type="Receipt", unit_cost=1.0, origin="TEST",
        )
        count = (await get_model("InventoryCount").create(
            name=f"Cycle {barcode}", location=self.warehouse.location_stock.id,
            count_type="Cycle", bins=[["link", [self.bin.id]]], include_zero_stock=False,
        ))[0]
        await count.action_start()
        return count, variant

    async def test_scan_the_bin_then_count_blind(self):
        count, variant = await self._cycle_count("20270071")
        shown = await self.bp.ui_count(count.id)
        self.assertTrue(shown["blind"])
        self.assertIsNone(shown["lines"][0]["expected_qty"])

        at = await self.bp.count_scan(count.id, f"LOC20270071")
        self.assertTrue(at["ok"], at.get("message"))
        self.assertEqual(at["bin"]["id"], self.bin.id)
        res = await self.bp.count_scan(count.id, "20270071", bin_id=self.bin.id)
        self.assertEqual((res["line"]["bin_id"], res["line"]["counted_qty"]), (self.bin.id, 1))
        self.assertIsNone(res["line"]["expected_qty"])

    async def test_a_mismatch_stays_on_the_count_and_the_recount_starts_from_zero(self):
        count, variant = await self._cycle_count("20270072")
        await self.bp.count_scan(count.id, "20270072", bin_id=self.bin.id)  # 1 of 4
        outcome = await self.bp.ui_validate_count(count.id)
        self.assertFalse(outcome["ok"])
        self.assertEqual(outcome["state"], "In Progress")

        res = await self.bp.count_scan(count.id, "20270072", bin_id=self.bin.id)
        self.assertEqual(res["line"]["counted_qty"], 1)  # restarted, not 2
        self.assertFalse(res["line"]["needs_recount"])

        typed = await self.bp.count_set(count.id, res["line"]["id"], 4)
        self.assertEqual(typed["line"]["counted_qty"], 4)
        self.assertTrue((await self.bp.ui_validate_count(count.id))["ok"])

    async def test_a_bin_off_the_count_is_refused(self):
        count, _ = await self._cycle_count("20270073")
        other = (await get_model("Location").create(
            name="Elsewhere 20270073", location_type="Storage", barcode="LOCX20270073",
        ))[0]
        res = await self.bp.count_scan(count.id, "LOCX20270073")
        self.assertFalse(res["ok"])


class TestEnterpriseGating(TestCase):
    async def test_module_is_gated(self):
        from fullfinity.engine.licensing import is_enterprise_module

        self.assertTrue(is_enterprise_module("barcode_picking"))


class TestManualQuantity(BarcodePickingTestBase):
    """Manual quantity entry: set a line's picked qty directly (not +1), for a measured /
    decimal-UoM line where scanning a unit at a time doesn't apply."""

    async def test_set_line_qty_sets_not_increments(self):
        transfer, variant, line = await self._transfer_with_line(barcode="20250500", planned=5)
        res = await self.bp.set_line_qty(transfer.id, line.id, 3)
        self.assertTrue(res["ok"], res.get("message"))
        self.assertEqual(res["line"]["done_qty"], 3)
        # Setting again REPLACES (a set, not an increment) — 3 then 2 gives 2, not 5.
        res2 = await self.bp.set_line_qty(transfer.id, line.id, 2)
        self.assertEqual(res2["line"]["done_qty"], 2)

    async def test_set_line_qty_rejects_over_planned(self):
        transfer, variant, line = await self._transfer_with_line(barcode="20250501", planned=5)
        res = await self.bp.set_line_qty(transfer.id, line.id, 6)
        self.assertFalse(res["ok"])
        self.assertEqual(res["sound"], "error")

    async def test_set_line_qty_accepts_decimal_on_decimal_uom(self):
        # A product measured in a decimal UoM (rounding < 1) — the catch-weight-ish case the
        # scanner previously couldn't record at all (each scan was +1, no manual entry).
        decimal_uom = await get_model("UoM").filter(rounding__lt=1).order_by("rounding ASC").first()
        if not decimal_uom:
            self.skipTest("no decimal UoM seeded")
        product = await get_model("Product").create(
            name="Bulk measured", track_inventory=True, uom=decimal_uom.id
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        transfer = await get_model("Transfer").create(
            transfer_type=self.receipt_type.id,
            warehouse=self.warehouse.id,
            source_location=self.supplier_location.id,
            dest_location=self.dest_location.id,
        )
        await get_model("TransferPlan").create(
            transfer=transfer.id, product_variant=variant.id, quantity=10
        )
        await transfer.action_confirm()
        line = await get_model("TransferLine").filter(transfer=transfer.id).first()
        res = await self.bp.set_line_qty(transfer.id, line.id, 2.5)
        self.assertTrue(res["ok"], res.get("message"))
        self.assertAlmostEqual(res["line"]["done_qty"], decimal_uom.round_qty(2.5), places=6)
