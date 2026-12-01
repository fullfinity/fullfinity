# SPDX-License-Identifier: Apache-2.0
"""
Tests for backorder creation from partial deliveries/receipts.

Tests that partial fulfillment creates backorders with correct remaining
quantities, backorder links, auto-confirmation, and the full backorder chain
lifecycle.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k "test_backorder"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestBackorderCreation(TestCase):
    """Test backorder creation from partial deliveries."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="Backorder Co")

        self.stock_location = await Location.create(
            name="BO Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="BO Customer",
            location_type="Customer",
        )
        self.supplier_location = await Location.create(
            name="BO Supplier",
            location_type="Supplier",
        )
        self.warehouse = await Warehouse.create(
            name="BO Warehouse",
            code="BO-WH",
            company=self.company,
        )

        # Delivery type with backorders enabled
        self.delivery_type = await TransferType.create(
            name="BO Deliveries",
            code="BO-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            backorder_policy="Ask",
            reservation_policy="Partial",
        )

        # Delivery type with backorders disabled
        self.no_backorder_type = await TransferType.create(
            name="BO No Backorder",
            code="BO-NB",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            backorder_policy="Never",
            reservation_policy="Partial",
        )

        # Receipt type with backorders
        self.receipt_type = await TransferType.create(
            name="BO Receipts",
            code="BO-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
            backorder_policy="Ask",
        )

        self.product = await Product.create(
            name="BO Product",
            track_inventory=True,
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Pre-stock 100 units for delivery tests
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=100,
        )

    async def _create_and_confirm_delivery(self, qty, transfer_type=None):
        """Helper: create a delivery transfer, add plan, and confirm."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        tt = transfer_type or self.delivery_type
        transfer = await Transfer.create(
            transfer_type=tt,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=qty,
        )
        await transfer.action_confirm()
        return transfer

    async def test_partial_delivery_creates_backorder(self):
        """Order 10, deliver 6 → backorder for 4 created."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        transfer = await self._create_and_confirm_delivery(10)

        # Set done_qty to 6 (partial)
        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=6)

        await transfer.with_ctx(create_backorder=True).action_validate()

        # Original should be Done
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

        # Backorder should exist
        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)

    async def test_backorder_links_to_original(self):
        """Backorder.backorder_of points to the original transfer."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        transfer = await self._create_and_confirm_delivery(10)

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=6)

        await transfer.with_ctx(create_backorder=True).action_validate()

        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)
        await backorder.fetch_related("backorder_of")
        self.assertEqual(backorder.backorder_of.id, transfer.id)

    async def test_backorder_auto_confirmed(self):
        """Backorder is auto-confirmed (Ready or Waiting)."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        transfer = await self._create_and_confirm_delivery(10)

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=6)

        await transfer.with_ctx(create_backorder=True).action_validate()

        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)
        self.assertIn(backorder.state, ["Waiting", "Ready"])

    async def test_backorder_has_correct_remaining_qty(self):
        """Backorder plan qty = original planned - done = 4."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await self._create_and_confirm_delivery(10)

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=6)

        await transfer.with_ctx(create_backorder=True).action_validate()

        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)

        # Check backorder's plan quantity
        plans = await TransferPlan.filter(transfer=backorder).all()
        total_plan_qty = sum(p.quantity for p in plans)
        self.assertAlmostEqual(total_plan_qty, 4.0, places=2)

    async def test_no_backorder_when_fully_delivered(self):
        """Deliver all 10 → no backorder created."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        transfer = await self._create_and_confirm_delivery(10)

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)

        await transfer.action_validate()

        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNone(backorder)

    async def test_no_backorder_when_disabled(self):
        """TransferType.backorder_policy=Never → no backorder on partial."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        transfer = await self._create_and_confirm_delivery(10, self.no_backorder_type)

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=6)

        await transfer.action_validate()

        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNone(backorder)

    async def test_partial_validate_prompts_backorder_wizard(self):
        """Partial validate with no decision returns the backorder wizard action."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        transfer = await self._create_and_confirm_delivery(10)

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=6)

        result = await transfer.action_validate()

        # A wizard action is returned instead of completing the transfer
        self.assertIsInstance(result, dict)
        self.assertEqual(result.get("type"), "wizard")
        self.assertEqual(result.get("model"), "TransferBackorderWizard")

        # Transfer is untouched — still awaiting the user's decision
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertNotEqual(transfer.state, "Done")
        self.assertIsNone(await Transfer.filter(backorder_of=transfer.id).first())

    async def test_no_backorder_choice_drops_remainder(self):
        """Choosing No Backorder validates and drops the undelivered quantity."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        transfer = await self._create_and_confirm_delivery(10)

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=6)

        await transfer.with_ctx(create_backorder=False).action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")
        self.assertIsNone(await Transfer.filter(backorder_of=transfer.id).first())

    async def test_no_backorder_releases_what_was_held_for_the_remainder(self):
        """Dropping the balance drops its reservation too. A Done transfer used to keep the
        undelivered units reserved forever — available stock read short with nothing open
        that would ever move them."""
        StockReservation = get_model("StockReservation")
        TransferLine = get_model("TransferLine")

        transfer = await self._create_and_confirm_delivery(10)
        for line in await TransferLine.filter(transfer=transfer).all():
            await line.update(done_qty=6)

        await transfer.with_ctx(create_backorder=False).action_validate()

        still_held = await StockReservation.filter(
            origin_model="Transfer", origin_id=transfer.id,
            state__in=["Reserved", "Partially Consumed"],
        ).count()
        self.assertEqual(still_held, 0)

    async def test_backorder_wizard_create_action(self):
        """TransferBackorderWizard.action_create_backorder creates the backorder."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        TransferBackorderWizard = get_model("TransferBackorderWizard")

        transfer = await self._create_and_confirm_delivery(10)

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=6)

        wizard = await TransferBackorderWizard.new(
            {"transfer": transfer.id}, ctx={"active_id": transfer.id}
        )
        await wizard.action_create_backorder()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")
        self.assertIsNotNone(await Transfer.filter(backorder_of=transfer.id).first())

    async def test_backorder_wizard_lists_remainder_with_uom(self):
        """The wizard's grid reports each outstanding plan with its product and unit."""
        TransferLine = get_model("TransferLine")
        TransferPlan = get_model("TransferPlan")
        TransferBackorderWizard = get_model("TransferBackorderWizard")

        transfer = await self._create_and_confirm_delivery(10)

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=6)

        defaults = await TransferBackorderWizard._default_get({"active_id": transfer.id})

        rows = defaults.get("lines") or []
        self.assertEqual(len(rows), 1)
        row = rows[0]

        plan = await TransferPlan.filter(transfer=transfer.id).first()
        await plan.fetch_related("product_variant", "uom")
        await row.fetch_related("product_variant", "uom")

        self.assertEqual(row.product_variant.id, plan.product_variant.id)
        # The unit travels with the quantity so the cell can round and label it —
        # falling back to the product's stocking unit for a plan that carries none,
        # which is the unit its own quantity is already measured in.
        expected_uom = plan.uom or await plan.product_variant.stock_uom()
        self.assertIsNotNone(expected_uom)
        self.assertIsNotNone(row.uom)
        self.assertEqual(row.uom.id, expected_uom.id)
        self.assertAlmostEqual(row.quantity, 4)

    async def test_backorder_wizard_no_action(self):
        """TransferBackorderWizard.action_no_backorder drops the remainder."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        TransferBackorderWizard = get_model("TransferBackorderWizard")

        transfer = await self._create_and_confirm_delivery(10)

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=6)

        wizard = await TransferBackorderWizard.new(
            {"transfer": transfer.id}, ctx={"active_id": transfer.id}
        )
        await wizard.action_no_backorder()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")
        self.assertIsNone(await Transfer.filter(backorder_of=transfer.id).first())


class TestBackorderChain(TestCase):
    """Test backorder of backorder (chain of partial deliveries)."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="BO Chain Co")

        self.stock_location = await Location.create(
            name="BO Chain Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="BO Chain Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="BO Chain WH",
            code="BO-CH",
            company=self.company,
        )

        self.delivery_type = await TransferType.create(
            name="BO Chain Deliveries",
            code="BOCH-O",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            backorder_policy="Ask",
            reservation_policy="Partial",
        )

        self.product = await Product.create(
            name="BO Chain Product",
            track_inventory=True,
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Pre-stock 100 units
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=100,
        )

    async def test_backorder_of_backorder(self):
        """Partial deliver backorder → creates another backorder."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        # Create delivery for 10
        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=10,
        )
        await transfer.action_confirm()

        # Deliver 4 of 10
        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=4)
        await transfer.with_ctx(create_backorder=True).action_validate()

        # First backorder should exist with 6 remaining
        backorder1 = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder1)

        # Deliver 3 of 6 from backorder
        bo_lines = await TransferLine.filter(transfer=backorder1).all()
        for line in bo_lines:
            await line.update(done_qty=3)
        await backorder1.with_ctx(create_backorder=True).action_validate()

        # Second backorder should exist with 3 remaining
        backorder2 = await Transfer.filter(backorder_of=backorder1.id).first()
        self.assertIsNotNone(backorder2)

        bo2_plans = await TransferPlan.filter(transfer=backorder2).all()
        total_remaining = sum(p.quantity for p in bo2_plans)
        self.assertAlmostEqual(total_remaining, 3.0, places=2)

    async def test_validate_backorder_completes_demand(self):
        """Original 10, deliver 6+4 across 2 transfers → total moved = 10."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        initial_stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        initial_qty = initial_stock.quantity if initial_stock else 0

        # Create and confirm delivery for 10
        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=10,
        )
        await transfer.action_confirm()

        # Deliver 6
        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=6)
        await transfer.with_ctx(create_backorder=True).action_validate()

        # Find and validate backorder (deliver remaining 4)
        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)

        bo_lines = await TransferLine.filter(transfer=backorder).all()
        for line in bo_lines:
            await line.update(done_qty=line.planned_qty)
        await backorder.action_validate()

        # No second backorder (fully delivered)
        backorder2 = await Transfer.filter(backorder_of=backorder.id).first()
        self.assertIsNone(backorder2)

        # Stock should have decreased by 10
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        self.assertAlmostEqual(stock.quantity, initial_qty - 10.0, places=2)


class TestBackorderReceipt(TestCase):
    """Test backorder creation from partial receipts."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")

        self.company = await Company.create(name="BO Receipt Co")

        self.supplier_location = await Location.create(
            name="BO Receipt Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="BO Receipt Stock",
            location_type="Storage",
        )
        self.warehouse = await Warehouse.create(
            name="BO Receipt WH",
            code="BO-RH",
            company=self.company,
        )

        self.receipt_type = await TransferType.create(
            name="BO Receipt Type",
            code="BOREC",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
            backorder_policy="Ask",
        )

        self.product = await Product.create(
            name="BO Receipt Product",
            track_inventory=True,
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

    async def test_partial_receipt_creates_backorder(self):
        """Receive 7 of 10 → backorder for 3."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=10,
        )
        await transfer.action_confirm()

        # Receive 7 of 10
        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(done_qty=7)
        await transfer.with_ctx(create_backorder=True).action_validate()

        # Backorder should have plan for remaining 3
        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)

        plans = await TransferPlan.filter(transfer=backorder).all()
        total_remaining = sum(p.quantity for p in plans)
        self.assertAlmostEqual(total_remaining, 3.0, places=2)

    async def test_receipt_backorder_full_stock(self):
        """After receipt + backorder receipt, total stock = 10."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=10,
        )
        await transfer.action_confirm()

        # Receive 7
        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(done_qty=7)
        await transfer.with_ctx(create_backorder=True).action_validate()

        # Receive remaining 3 from backorder
        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)

        bo_lines = await TransferLine.filter(transfer=backorder).all()
        for boline in bo_lines:
            await boline.update(done_qty=boline.planned_qty)
        await backorder.action_validate()

        # Total stock should be 10
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 10.0, places=2)
