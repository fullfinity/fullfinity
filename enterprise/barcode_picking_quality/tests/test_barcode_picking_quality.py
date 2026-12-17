# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The quality inspection, run from the barcode scanner.

Validating a receipt into a quality-control location answers with the inspection. The
scanner used to refuse it ("open it in Inventory"); with this bridge Validate returns the
checks, the operator records them on the device, and finishing validates through the same
gate the back office uses.

Run with:
    ./fullfinity-server -c config.yaml test --module barcode_picking_quality
"""

from fullfinity.engine.base import AccessError, UserError, get_model
from fullfinity.engine.testing import TestCase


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


class TestScannerInspection(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.bp = _ApiInvoker("BarcodePicking")
        self.supplier_location = await Location.create(name="BQ Supplier", location_type="Supplier")
        self.quality_location = await Location.create(name="BQ Quality", location_type="Storage")
        self.warehouse = await get_model("Warehouse").create(name="BQ WH", code="BQ-WH")
        self.receipt_type = await get_model("TransferType").create(
            name="BQ Receipt", code="BQ-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.quality_location,
        )
        self.product = await Product.create(name="BQ Product", track_inventory=True, tracking="None")
        self.variant = await ProductVariant.filter(product=self.product).first()
        await self.variant.update(barcode="BQ-0001")

    async def _point(self, **vals):
        defaults = {
            "name": "Inspect BQ Product",
            "products": [["link", [self.product.id]]],
            "control_location": self.quality_location,
            "check_type": "Pass-Fail",
            "frequency": "Every",
            "is_mandatory": True,
            "gate_policy": "Block",
        }
        defaults.update(vals)
        return await get_model("QualityControlPoint").create(**defaults)

    async def _scanned_receipt(self, qty=2):
        Transfer = get_model("Transfer")
        receipt = await Transfer.create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.supplier_location, dest_location=self.quality_location,
        )
        await get_model("TransferPlan").create(transfer=receipt, product_variant=self.variant, quantity=qty)
        await receipt.action_confirm()
        for _ in range(qty):
            res = await self.bp.scan(receipt.id, "BQ-0001")
            self.assertTrue(res["ok"], res)
        return receipt

    async def _state(self, transfer):
        return (await get_model("Transfer").filter(id=transfer.id).first()).state

    async def test_validate_opens_the_inspection_on_the_device(self):
        await self._point()
        receipt = await self._scanned_receipt()

        res = await self.bp.ui_validate(receipt.id)

        self.assertTrue(res["needs_inspection"])
        self.assertEqual(len(res["checks"]), 1)
        row = res["checks"][0]
        self.assertEqual(row["title"], "Inspect BQ Product")
        self.assertEqual(row["state"], "To Do")
        self.assertNotEqual(await self._state(receipt), "Done")

    async def test_recording_the_checks_then_finishing_receives_the_goods(self):
        await self._point()
        receipt = await self._scanned_receipt()
        check = (await self.bp.ui_validate(receipt.id))["checks"][0]

        row = await self.bp.ui_check_pass(check["id"], note="Looks fine")
        self.assertEqual(row["state"], "Pass")
        self.assertEqual(row["note"], "Looks fine")

        res = await self.bp.ui_finish_inspection(receipt.id)
        self.assertTrue(res["ok"])
        self.assertFalse(res.get("needs_inspection"))
        self.assertEqual(await self._state(receipt), "Done")

    async def test_finishing_with_a_mandatory_check_unrecorded_is_refused(self):
        """The same gate as the back office: a Block check must have a result first."""
        await self._point()
        receipt = await self._scanned_receipt()
        await self.bp.ui_validate(receipt.id)

        with self.assertRaises(UserError):
            await self.bp.ui_finish_inspection(receipt.id)
        self.assertNotEqual(await self._state(receipt), "Done")

    async def test_a_failed_check_lets_the_goods_arrive_held_with_an_alert(self):
        await self._point()
        receipt = await self._scanned_receipt()
        check = (await self.bp.ui_validate(receipt.id))["checks"][0]

        row = await self.bp.ui_check_fail(check["id"])
        self.assertEqual(row["state"], "Fail")
        self.assertTrue(row["blocks_release"])
        await self.bp.ui_finish_inspection(receipt.id)

        self.assertEqual(await self._state(receipt), "Done")
        self.assertTrue(await get_model("QualityAlert").filter(check=check["id"]).exists())

    async def test_measurement_is_scored_and_a_blank_one_refused(self):
        await self._point(check_type="Measure", tolerance_min=1.0, tolerance_max=2.0)
        receipt = await self._scanned_receipt()
        check = (await self.bp.ui_validate(receipt.id))["checks"][0]

        with self.assertRaises(UserError):
            await self.bp.ui_check_measure(check["id"], None)
        self.assertEqual(
            (await get_model("QualityCheck").filter(id=check["id"]).first()).state, "To Do"
        )
        self.assertEqual((await self.bp.ui_check_measure(check["id"], 3.0))["state"], "Fail")
        self.assertEqual((await self.bp.ui_check_measure(check["id"], 1.5))["state"], "Pass")

    async def test_an_instruction_is_acknowledged(self):
        await self._point(check_type="Instruction", instruction="Check the seal is intact.")
        receipt = await self._scanned_receipt()
        check = (await self.bp.ui_validate(receipt.id))["checks"][0]
        self.assertEqual(check["instruction"], "Check the seal is intact.")

        self.assertEqual((await self.bp.ui_check_ack(check["id"]))["state"], "Pass")
        await self.bp.ui_finish_inspection(receipt.id)
        self.assertEqual(await self._state(receipt), "Done")

    async def test_an_overridden_check_cannot_be_re_recorded(self):
        await self._point()
        receipt = await self._scanned_receipt()
        check_id = (await self.bp.ui_validate(receipt.id))["checks"][0]["id"]
        await self.bp.ui_check_fail(check_id)
        row = await self.bp.ui_check_override(check_id, "Customer accepted the deviation")
        self.assertTrue(row["overridden"])

        with self.assertRaises(UserError):
            await self.bp.ui_check_pass(check_id)

    async def test_a_picker_runs_the_inspection_but_cannot_grant_a_concession(self):
        """The dock operator holding only the Picker role can validate, inspect and receive —
        and recording a result is not the authority to release a failure."""
        await self._point()
        receipt = await self._scanned_receipt()

        async with self.act_as_role("barcode_picking_operator_group"):
            check_id = (await self.bp.ui_validate(receipt.id))["checks"][0]["id"]
            self.assertEqual((await self.bp.ui_check_fail(check_id))["can_override"], False)
            with self.assertRaises(AccessError):
                await self.bp.ui_check_override(check_id, "Looks usable")
            await self.bp.ui_finish_inspection(receipt.id)

        self.assertEqual(await self._state(receipt), "Done")
