"""
Quality gate + check-generation tests (inventory binding).

Covers the inbound flow end to end:
  - a control point bound to a control location generates a per-line check on arrival
  - releasing from the control location returns the inspection wizard while a mandatory
    check is open
  - passing the check lets the line release to stock
  - an unresolved Block check holds the line (backorders in the control location)

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module quality -k "test_quality"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param


class TestQualityGate(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")
        QualityControlPoint = get_model("QualityControlPoint")

        await set_param("quality_use_control", "true")

        self.company = await Company.create(name="QC Co")
        self.supplier_location = await Location.create(name="QC Supplier", location_type="Supplier")
        self.quality_location = await Location.create(name="QC Quality", location_type="Storage")
        self.stock_location = await Location.create(name="QC Stock", location_type="Storage")
        self.warehouse = await Warehouse.create(name="QC WH", code="QC-WH", company=self.company)

        # Receipt: Supplier -> Quality (goods arrive for inspection)
        self.receipt_type = await TransferType.create(
            name="QC Receipt", code="QC-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.quality_location,
            create_backorder=True,
        )
        # Release: Quality -> Stock (the gated hop)
        self.release_type = await TransferType.create(
            name="QC Release", code="QC-REL", direction="Internal", move_type="Internal",
            warehouse=self.warehouse,
            default_source_location=self.quality_location,
            default_dest_location=self.stock_location,
            create_backorder=True,
            reservation_policy="Partial",
        )

        self.product = await Product.create(name="QC Product", product_type="Storable", tracking="None")
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Mandatory Block control point bound to the quality location for this product.
        self.point = await QualityControlPoint.create(
            name="Inspect QC Product",
            product=self.product,
            control_location=self.quality_location,
            check_type="Pass-Fail",
            frequency="Every",
            is_mandatory=True,
            gate_policy="Block",
        )

    async def _receive(self, qty=10):
        """Receive `qty` into the quality location (generates the check + stock there)."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.supplier_location, dest_location=self.quality_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=qty)
        await transfer.action_confirm()
        for line in await TransferLine.filter(transfer=transfer).all():
            await line.update(done_qty=qty)
        await transfer.action_validate()
        return transfer

    async def _build_release(self, qty=10):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.release_type, warehouse=self.warehouse,
            source_location=self.quality_location, dest_location=self.stock_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=qty)
        await transfer.action_confirm()
        for line in await TransferLine.filter(transfer=transfer).all():
            await line.update(done_qty=qty)
        return transfer

    async def test_check_generated_on_arrival(self):
        """Receiving into the control location spawns one per-line To-Do check."""
        QualityCheck = get_model("QualityCheck")
        await self._receive(10)

        checks = await QualityCheck.filter(control_point=self.point.id).all()
        self.assertEqual(len(checks), 1)
        c = checks[0]
        self.assertEqual(c.state, "To Do")
        self.assertTrue(c.is_mandatory)
        self.assertEqual(c.gate_policy, "Block")
        self.assertEqual(c.location_id, self.quality_location.id)
        self.assertEqual(c.product_variant_id, self.variant.id)

    async def test_gate_returns_wizard_when_check_open(self):
        """Releasing with an open mandatory check returns the inspection wizard, no stock moved."""
        await self._receive(10)
        transfer = await self._build_release(10)

        result = await transfer.action_validate()

        self.assertIsInstance(result, dict)
        self.assertEqual(result.get("type"), "wizard")
        self.assertEqual(result.get("model"), "QualityCheckWizard")
        self.assertTrue(result.get("ctx", {}).get("check_ids"))

        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertNotEqual(transfer.state, "Done")

    async def test_pass_then_release_completes(self):
        """Passing the check lets the line release to stock on finalize."""
        QualityCheck = get_model("QualityCheck")
        StockLevel = get_model("StockLevel")
        await self._receive(10)
        transfer = await self._build_release(10)
        await transfer.action_validate()  # returns wizard

        check = await QualityCheck.filter(location=self.quality_location.id, state="To Do").first()
        await check.action_pass()

        # Wizard finalize re-runs the gated transition with the bypass flag.
        await transfer.with_ctx(quality_checks_done=True).action_validate()

        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")
        stock = await StockLevel.filter(product_variant=self.variant, location=self.stock_location).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 10.0, places=2)

    async def test_blocked_line_not_released(self):
        """An unresolved Block check holds the line — nothing reaches stock; the goods remain
        quarantined in the control location and the transfer does not complete."""
        StockLevel = get_model("StockLevel")
        Transfer = get_model("Transfer")
        await self._receive(10)
        transfer = await self._build_release(10)
        await transfer.action_validate()  # returns wizard

        # Operator closes the wizard without passing — finalize holds the line (done_qty 0).
        await transfer.with_ctx(quality_checks_done=True).action_validate()

        # Nothing reached stock; the 10 units remain in the quality location.
        stock = await StockLevel.filter(product_variant=self.variant, location=self.stock_location).first()
        self.assertTrue(stock is None or abs(stock.quantity) < 1e-9)
        quarantined = await StockLevel.filter(product_variant=self.variant, location=self.quality_location).first()
        self.assertIsNotNone(quarantined)
        self.assertAlmostEqual(quarantined.quantity, 10.0, places=2)

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertNotEqual(transfer.state, "Done")
