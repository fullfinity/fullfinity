# SPDX-License-Identifier: Apache-2.0
"""Print-on-done label automation — lives in barcode (it reads TransferType.print_on_done).

The barcode module adds the Transfer.action_validate override + _print_on_done_labels;
inventory never references the barcode-only field, so this is tested here where barcode
(and its inventory dependency) are installed.
"""

from fullfinity.engine.api.api import execute_method
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Req:
    """Minimal stand-in for the FastAPI request the endpoint reads its body from."""

    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class TestPrintOnDoneSelection(TestCase):
    async def test_selects_lot_label_report(self):
        """A done transfer with a tracked lot yields the lot-label report directive."""
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")

        warehouse = await Warehouse.filter().first()
        receipt_type = await TransferType.filter(move_type__eq="Receipt").first()
        if not warehouse or not receipt_type:
            self.skipTest("missing warehouse/receipt type fixture")

        product = await Product.create(
            name="Print On Done Product", track_inventory=True, tracking="Lot", barcode="0345312000001"
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        lot = await Lot.create(name="PD-LOT", product=product.id, lot_type="Lot")

        transfer = await Transfer.create(transfer_type=receipt_type.id, warehouse=warehouse.id)
        await TransferLine.create(
            transfer=transfer.id, product_variant=variant.id, planned_qty=1, done_qty=1, lot=lot.id
        )
        await transfer.fetch_related("lines")
        result = await transfer._print_on_done_labels()
        self.assertIsNotNone(result)
        self.assertEqual(result["type"], "report")
        self.assertEqual(result["model"], "Lot")
        self.assertIn(lot.id, result["instance_ids"])
        self.assertTrue(result["reload"])

    async def test_mark_all_done_wizard_forwards_the_label_print(self):
        """The label print survives the "Mark Transfer Done" dialog.

        A freshly exploded transfer carries Qty Done 0 on every line, so pressing Mark
        Done always routes through TransferValidateWizard — the path a multi-step chain
        leg can only ever take. The wizard used to answer a bare close, dropping the
        print directive validation had just built, so print-on-done never fired from the
        UI on those legs.
        """
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")
        TransferValidateWizard = get_model("TransferValidateWizard")

        warehouse = await Warehouse.filter().first()
        receipt_type = await TransferType.filter(move_type__eq="Receipt").first()
        if not warehouse or not receipt_type:
            self.skipTest("missing warehouse/receipt type fixture")

        await receipt_type.update(print_on_done=True)

        product = await Product.create(
            name="Wizard Label Product", track_inventory=True, tracking="Lot", barcode="0345312000002"
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        lot = await Lot.create(name="WZ-LOT", product=product.id, lot_type="Lot")

        transfer = await Transfer.create(transfer_type=receipt_type.id, warehouse=warehouse.id)
        await TransferPlan.create(transfer=transfer.id, product_variant=variant.id, quantity=3)
        await transfer.action_confirm()

        # The lot the operator recorded on the receipt, with Qty Done still untouched.
        line = await TransferLine.filter(transfer=transfer.id).first()
        await line.update(lot=lot.id)
        self.assertEqual(line.done_qty or 0, 0)

        wizard = await TransferValidateWizard.new(
            {"transfer": transfer.id}, ctx={"active_id": transfer.id}
        )
        result = await wizard.action_mark_all_done()

        self.assertEqual(result["type"], "report")
        self.assertEqual(result["model"], "Lot")
        self.assertIn(lot.id, result["instance_ids"])
        # Forwarded from the operation, not generated to keep the dialog open.
        self.assertTrue(result["close"])

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

    async def test_endpoint_carries_close_and_reload_on_the_printed_pdf(self):
        """The PDF replaces the JSON body, so `close`/`reload` must ride on headers.

        /api/execute renders a report result inline instead of returning it, which drops
        every other key in the dict. Without the headers the client sees an anonymous file
        download: the label prints, the wizard stays open over an already-validated
        transfer, and the view behind it never refreshes.
        """
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        Lot = get_model("Lot")

        warehouse = await Warehouse.filter().first()
        receipt_type = await TransferType.filter(move_type__eq="Receipt").first()
        if not warehouse or not receipt_type:
            self.skipTest("missing warehouse/receipt type fixture")

        await receipt_type.update(print_on_done=True)

        product = await Product.create(
            name="Endpoint Label Product", track_inventory=True, tracking="Lot", barcode="0345312000003"
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        lot = await Lot.create(name="EP-LOT", product=product.id, lot_type="Lot")

        transfer = await Transfer.create(transfer_type=receipt_type.id, warehouse=warehouse.id)
        await TransferPlan.create(transfer=transfer.id, product_variant=variant.id, quantity=1)
        await transfer.action_confirm()
        line = await TransferLine.filter(transfer=transfer.id).first()
        await line.update(lot=lot.id)

        # Rendering resolves the report against the acting user, so drive it as one.
        async with self.act_as_role("inventory_manager_group"):
            response = await execute_method(
                "TransferValidateWizard",
                "action_mark_all_done",
                request=_Req(
                    {
                        "request_body": {
                            "inputs": {"transfer": transfer.id, "create_backorder": True},
                            "context": {"active_id": transfer.id},
                        }
                    }
                ),
            )

        self.assertEqual(response.headers.get("x-action-close"), "1")
        self.assertEqual(response.headers.get("x-action-reload"), "1")
        self.assertIn("pdf", response.media_type)
        self.assertTrue(response.body)

    async def test_mark_all_done_wizard_closes_when_nothing_to_print(self):
        """With no labels to print the wizard still answers its ordinary close."""
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferValidateWizard = get_model("TransferValidateWizard")

        warehouse = await Warehouse.filter().first()
        receipt_type = await TransferType.filter(move_type__eq="Receipt").first()
        if not warehouse or not receipt_type:
            self.skipTest("missing warehouse/receipt type fixture")

        await receipt_type.update(print_on_done=True)

        product = await Product.create(name="Wizard Untracked Product", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()

        transfer = await Transfer.create(transfer_type=receipt_type.id, warehouse=warehouse.id)
        await TransferPlan.create(transfer=transfer.id, product_variant=variant.id, quantity=2)
        await transfer.action_confirm()

        wizard = await TransferValidateWizard.new(
            {"transfer": transfer.id}, ctx={"active_id": transfer.id}
        )
        result = await wizard.action_mark_all_done()

        self.assertEqual(result["type"], "close")
        self.assertTrue(result["reload"])

    async def test_returns_none_when_nothing_labellable(self):
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Transfer = get_model("Transfer")

        warehouse = await Warehouse.filter().first()
        receipt_type = await TransferType.filter(move_type__eq="Receipt").first()
        if not warehouse or not receipt_type:
            self.skipTest("missing warehouse/receipt type fixture")

        transfer = await Transfer.create(transfer_type=receipt_type.id, warehouse=warehouse.id)
        await transfer.fetch_related("lines")
        self.assertIsNone(await transfer._print_on_done_labels())
