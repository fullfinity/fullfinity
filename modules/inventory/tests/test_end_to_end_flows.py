# SPDX-License-Identifier: Apache-2.0
"""
Tests for end-to-end inventory flows.

Tests multi-step warehouse receipt/delivery, chain transfer propagation,
complete receipt→stock→delivery cycle, and reservation consumption through
the full transfer lifecycle.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k "test_end_to_end"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestReceiptToStockFlow(TestCase):
    """Test complete receipt → stock level creation flow."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")

        self.company = await Company.create(name="E2E Receipt Co")

        self.supplier_location = await Location.create(
            name="E2E Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="E2E Stock",
            location_type="Storage",
        )
        self.warehouse = await Warehouse.create(
            name="E2E Receipt WH",
            code="E2E-R",
            company=self.company,
        )
        self.receipt_type = await TransferType.create(
            name="E2E Receipts",
            code="E2E-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
        )

        self.product = await Product.create(
            name="E2E Product",
            track_inventory=True,
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

    async def test_receipt_creates_stock_and_moves(self):
        """Full receipt flow: Draft → Confirm → Validate → Done + stock + moves."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferMove = get_model("TransferMove")
        StockLevel = get_model("StockLevel")

        # Create transfer in Draft
        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        self.assertEqual(transfer.state, "Draft")

        # Add plan and confirm
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=25,
        )
        await transfer.action_confirm()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertIn(transfer.state, ["Waiting", "Ready"])

        # Lines should be created from plan explosion
        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertGreaterEqual(len(lines), 1)

        # Set done_qty and validate
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

        # Stock level should be created
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 25.0, places=2)

        # Transfer moves should exist
        moves = await TransferMove.filter(transfer=transfer).all()
        self.assertGreaterEqual(len(moves), 1)

    async def test_multiple_receipts_accumulate_stock(self):
        """Two receipts of 10 → stock = 20."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        for _ in range(2):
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
            line = await TransferLine.filter(transfer=transfer).first()
            await line.update(done_qty=10)
            await transfer.action_validate()

        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        self.assertAlmostEqual(stock.quantity, 20.0, places=2)


class TestDeliveryFromStock(TestCase):
    """Test delivery flow: stock → customer with reservations."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="E2E Delivery Co")

        self.stock_location = await Location.create(
            name="E2E Del Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="E2E Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="E2E Delivery WH",
            code="E2E-D",
            company=self.company,
        )
        self.delivery_type = await TransferType.create(
            name="E2E Deliveries",
            code="E2E-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="Partial",
        )

        self.product = await Product.create(
            name="E2E Delivery Product",
            track_inventory=True,
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Pre-stock 50 units
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=50,
        )

    async def test_delivery_reduces_stock_and_creates_moves(self):
        """Full delivery flow: Draft → Confirm (reserves) → Validate → Done."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferMove = get_model("TransferMove")
        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=20,
        )

        await transfer.action_confirm()

        # Reservations should exist after confirmation
        reservations = await StockReservation.filter(
            origin_model="Transfer",
            origin_id=transfer.id,
        ).all()
        self.assertGreaterEqual(len(reservations), 1)

        # Available stock should be reduced (50 - 20 reserved = 30 available)
        avail = await StockLevel.get_available_quantity(
            product_variant=self.variant,
            location=self.stock_location,
        )
        self.assertAlmostEqual(avail, 30.0, places=2)

        # Set done_qty and validate
        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

        # Stock should be reduced by 20
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        self.assertAlmostEqual(stock.quantity, 30.0, places=2)

        # Transfer moves should exist
        moves = await TransferMove.filter(transfer=transfer).all()
        self.assertGreaterEqual(len(moves), 1)

    async def test_reservation_consumed_on_validate(self):
        """After validation, reservations should be Consumed."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")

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

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

        # All reservations should be consumed or released
        active_reservations = await StockReservation.filter(
            origin_model="Transfer",
            origin_id=transfer.id,
            state="Reserved",
        ).all()
        self.assertEqual(len(active_reservations), 0)


class TestReceiptThenDelivery(TestCase):
    """Test complete cycle: receipt → stock → delivery."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")

        self.company = await Company.create(name="E2E Cycle Co")

        self.supplier_location = await Location.create(
            name="Cycle Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="Cycle Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="Cycle Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="Cycle WH",
            code="CYC-WH",
            company=self.company,
        )

        self.receipt_type = await TransferType.create(
            name="Cycle Receipts",
            code="CYC-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
        )
        self.delivery_type = await TransferType.create(
            name="Cycle Deliveries",
            code="CYC-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="Partial",
        )

        self.product = await Product.create(
            name="Cycle Product",
            track_inventory=True,
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

    async def test_full_cycle_receipt_to_delivery(self):
        """Receive 30, then deliver 15 → stock = 15."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        # -- Receipt Phase --
        receipt = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(
            transfer=receipt,
            product_variant=self.variant,
            quantity=30,
        )
        await receipt.action_confirm()
        line = await TransferLine.filter(transfer=receipt).first()
        await line.update(done_qty=30)
        await receipt.action_validate()

        # Verify stock = 30
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        self.assertAlmostEqual(stock.quantity, 30.0, places=2)

        # -- Delivery Phase --
        delivery = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=delivery,
            product_variant=self.variant,
            quantity=15,
        )
        await delivery.action_confirm()

        del_lines = await TransferLine.filter(transfer=delivery).all()
        for dline in del_lines:
            await dline.update(done_qty=dline.planned_qty)
        await delivery.action_validate()

        # Verify stock = 15
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        self.assertAlmostEqual(stock.quantity, 15.0, places=2)

    async def test_cancel_delivery_releases_reservation(self):
        """Cancel a confirmed delivery → reservation released, stock available again."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")

        TransferLine = get_model("TransferLine")

        # Receive 20
        receipt = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )
        await TransferPlan.create(transfer=receipt, product_variant=self.variant, quantity=20)
        await receipt.action_confirm()
        line = await TransferLine.filter(transfer=receipt).first()
        await line.update(done_qty=20)
        await receipt.action_validate()

        # Create and confirm delivery (reserves 10)
        delivery = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(transfer=delivery, product_variant=self.variant, quantity=10)
        await delivery.action_confirm()

        # Available should be 10 (20 on hand - 10 reserved)
        avail = await StockLevel.get_available_quantity(
            product_variant=self.variant,
            location=self.stock_location,
        )
        self.assertAlmostEqual(avail, 10.0, places=2)

        # Cancel the delivery
        await delivery.action_cancel()

        # Available should be 20 again
        avail_after = await StockLevel.get_available_quantity(
            product_variant=self.variant,
            location=self.stock_location,
        )
        self.assertAlmostEqual(avail_after, 20.0, places=2)


class TestMultiStepReceipt(TestCase):
    """Test two-step receipt: Supplier → Input → Stock."""

    async def setUp(self):
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.company = await Company.create(name="Multi Step Co")

        # Create warehouse with two-step reception
        self.warehouse = await Warehouse.create(
            name="Multi Step WH",
            code="MS-WH",
            company=self.company,
            reception_steps="Two-Step",
            delivery_steps="Direct",
        )

        self.product = await Product.create(
            name="Multi Step Product",
            track_inventory=True,
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

    async def test_two_step_receipt_creates_chain(self):
        """Two-step receipt: confirming receipt creates downstream internal transfer."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Location = get_model("Location")

        await self.warehouse.fetch_related("location_input", "location_stock")

        # Get the receipt transfer type for this warehouse
        receipt_type = await TransferType.filter(
            move_type="Receipt",
            warehouse=self.warehouse,
        ).first()

        if not receipt_type:
            self.skipTest("receipt transfer type not auto-created")

        supplier_loc = await Location.filter(location_type="Supplier").order_by("id ASC").first()

        # Create receipt
        transfer = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=self.warehouse,
            source_location=supplier_loc,
            dest_location=self.warehouse.location_input,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=10,
        )

        await transfer.action_confirm()

        # Should create a downstream internal transfer (Input → Stock)
        downstream = await Transfer.filter(origin_transfer=transfer).first()
        self.assertIsNotNone(downstream)
        self.assertEqual(downstream.source_location.id, self.warehouse.location_input.id)
        self.assertEqual(downstream.dest_location.id, self.warehouse.location_stock.id)

    async def test_two_step_receipt_full_flow(self):
        """Two-step receipt: validate both steps → stock at final location."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferType = get_model("TransferType")
        Location = get_model("Location")
        StockLevel = get_model("StockLevel")

        await self.warehouse.fetch_related("location_input", "location_stock")

        receipt_type = await TransferType.filter(
            move_type="Receipt",
            warehouse=self.warehouse,
        ).first()

        if not receipt_type:
            self.skipTest("receipt transfer type not auto-created")

        supplier_loc = await Location.filter(location_type="Supplier").order_by("id ASC").first()

        # Step 1: Supplier → Input
        transfer = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=self.warehouse,
            source_location=supplier_loc,
            dest_location=self.warehouse.location_input,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=15,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

        # Stock should be at Input location
        input_stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.warehouse.location_input,
        ).first()
        self.assertIsNotNone(input_stock)
        self.assertAlmostEqual(input_stock.quantity, 15.0, places=2)

        # Step 2: Input → Stock (downstream transfer)
        downstream = await Transfer.filter(origin_transfer=transfer).first()
        self.assertIsNotNone(downstream)

        # Confirm the downstream transfer if it's still in Draft
        downstream = await Transfer.filter(id=downstream.id).first()
        if downstream.state == "Draft":
            await downstream.action_confirm()

        downstream = await Transfer.filter(id=downstream.id).first()
        self.assertIn(downstream.state, ["Waiting", "Ready"])

        down_lines = await TransferLine.filter(transfer=downstream).all()
        for dline in down_lines:
            await dline.update(done_qty=dline.planned_qty)
        await downstream.action_validate()

        # Stock should now be at final Stock location
        final_stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.warehouse.location_stock,
        ).first()
        self.assertIsNotNone(final_stock)
        self.assertAlmostEqual(final_stock.quantity, 15.0, places=2)


class TestInternalTransfer(TestCase):
    """Test internal stock moves between storage locations."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="Internal Transfer Co")

        self.location_a = await Location.create(
            name="Zone A",
            location_type="Storage",
        )
        self.location_b = await Location.create(
            name="Zone B",
            location_type="Storage",
        )
        self.warehouse = await Warehouse.create(
            name="Internal WH",
            code="INT-WH",
            company=self.company,
        )

        self.internal_type = await TransferType.create(
            name="Internal Moves",
            code="INT-MV",
            direction="Internal",
            move_type="Internal",
            warehouse=self.warehouse,
            default_source_location=self.location_a,
            default_dest_location=self.location_b,
            reservation_policy="Partial",
        )

        self.product = await Product.create(
            name="Internal Product",
            track_inventory=True,
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Pre-stock 40 units at location A
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.location_a,
            quantity_change=40,
        )

    async def test_internal_transfer_moves_stock(self):
        """Internal transfer: 15 units from Zone A → Zone B."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        transfer = await Transfer.create(
            transfer_type=self.internal_type,
            warehouse=self.warehouse,
            source_location=self.location_a,
            dest_location=self.location_b,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=15,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

        # Zone A should have 25 (40 - 15)
        stock_a = await StockLevel.filter(
            product_variant=self.variant,
            location=self.location_a,
        ).first()
        self.assertAlmostEqual(stock_a.quantity, 25.0, places=2)

        # Zone B should have 15
        stock_b = await StockLevel.filter(
            product_variant=self.variant,
            location=self.location_b,
        ).first()
        self.assertIsNotNone(stock_b)
        self.assertAlmostEqual(stock_b.quantity, 15.0, places=2)

    async def test_internal_transfer_total_stock_unchanged(self):
        """Internal transfer doesn't change total stock across all locations."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        # Total stock before = 40
        transfer = await Transfer.create(
            transfer_type=self.internal_type,
            warehouse=self.warehouse,
            source_location=self.location_a,
            dest_location=self.location_b,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=10,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

        # Total across both locations should still be 40
        stock_a = await StockLevel.filter(
            product_variant=self.variant,
            location=self.location_a,
        ).first()
        stock_b = await StockLevel.filter(
            product_variant=self.variant,
            location=self.location_b,
        ).first()

        total = (stock_a.quantity if stock_a else 0) + (stock_b.quantity if stock_b else 0)
        self.assertAlmostEqual(total, 40.0, places=2)
