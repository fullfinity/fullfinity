# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestStockReservation(TestCase):
    """Test StockReservation model and reservation workflow."""

    async def setUp(self):
        """Set up test fixtures."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Warehouse = get_model("Warehouse")
        Location = get_model("Location")
        StockLevel = get_model("StockLevel")
        TransferType = get_model("TransferType")

        # Use demo variant or create a product (which auto-creates variant)
        self.variant = await ProductVariant.filter(identifier="demo_variant_widescreen").first()
        if self.variant:
            await self.variant.fetch_related("product")
            self.product = self.variant.product
        else:
            self.product = await Product.create(
                name="Test Product",
                track_inventory=True,
                tracking="None",
            )
            self.variant = await ProductVariant.filter(
                product=self.product,
                active=True,
            ).first()

        # Create a warehouse (creates locations automatically)
        self.warehouse = await Warehouse.create(
            name="Test Warehouse",
            code="TWH",
        )
        await self.warehouse.fetch_related("location_stock")
        self.stock_location = self.warehouse.location_stock

        # Create initial stock
        self.stock_level = await StockLevel.create(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=100,
        )

        # Get or create transfer types
        self.outbound_tt = await TransferType.filter(direction="Outbound").first()
        if not self.outbound_tt:
            self.outbound_tt = await TransferType.create(
                name="Delivery",
                code="OUT",
                direction="Outbound",
                move_type="Delivery",
            )

    async def test_reserve_stock_success(self):
        """Test successfully reserving stock."""
        StockReservation = get_model("StockReservation")

        # Reserve 30 units
        reservations = await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=30,
            origin_model="Test",
            origin_id=1,
            origin_reference="TEST-001",
        )

        self.assertEqual(len(reservations), 1)
        reservation = reservations[0]

        self.assertEqual(reservation.quantity, 30)
        self.assertEqual(reservation.state, "Reserved")
        self.assertEqual(reservation.quantity_consumed, 0)
        self.assertEqual(reservation.origin_reference, "TEST-001")

        # Check stock level reserved_quantity (computed from reservations)
        stock_level = await get_model("StockLevel").filter(id=self.stock_level.id).first()
        await stock_level.compute_reserved_quantity()
        self.assertEqual(stock_level.reserved_quantity, 30)
        self.assertEqual(stock_level.quantity, 100)

    async def test_reserve_stock_insufficient(self):
        """Test reserving more stock than available raises error."""
        StockReservation = get_model("StockReservation")

        with self.assertRaises(Exception):
            await StockReservation.reserve_stock(
                product_variant=self.variant,
                location=self.stock_location,
                quantity=150,  # More than 100 available
            )

    async def test_consume_reservation(self):
        """Test consuming a reservation."""
        StockReservation = get_model("StockReservation")

        # Reserve 50 units
        reservations = await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=50,
        )
        reservation = reservations[0]

        # Consume 30 units
        await reservation.consume(30)

        # Reload to get updated values
        reservation = await StockReservation.filter(id=reservation.id).first()

        self.assertEqual(reservation.quantity_consumed, 30)
        self.assertEqual(reservation.state, "Partially Consumed")

        # Check stock level reserved_quantity decreased (computed from reservations)
        stock_level = await get_model("StockLevel").filter(id=self.stock_level.id).first()
        await stock_level.compute_reserved_quantity()
        self.assertEqual(stock_level.reserved_quantity, 20)  # 50 - 30 consumed

    async def test_consume_full_reservation(self):
        """Test fully consuming a reservation."""
        StockReservation = get_model("StockReservation")

        # Reserve 50 units
        reservations = await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=50,
        )
        reservation = reservations[0]

        # Consume all 50 units
        await reservation.consume(50)

        # Reload
        reservation = await StockReservation.filter(id=reservation.id).first()

        self.assertEqual(reservation.quantity_consumed, 50)
        self.assertEqual(reservation.state, "Consumed")
        self.assertIsNotNone(reservation.consumed_date)

        # Check stock level reserved_quantity is 0 (computed from reservations)
        stock_level = await get_model("StockLevel").filter(id=self.stock_level.id).first()
        await stock_level.compute_reserved_quantity()
        self.assertEqual(stock_level.reserved_quantity, 0)

    async def test_release_reservation(self):
        """Test releasing a reservation."""
        StockReservation = get_model("StockReservation")

        # Reserve 40 units
        reservations = await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=40,
        )
        reservation = reservations[0]

        # Release the reservation
        await reservation.release()

        # Reload
        reservation = await StockReservation.filter(id=reservation.id).first()

        self.assertEqual(reservation.state, "Released")

        # Check stock level reserved_quantity is 0 (computed from reservations)
        stock_level = await get_model("StockLevel").filter(id=self.stock_level.id).first()
        await stock_level.compute_reserved_quantity()
        self.assertEqual(stock_level.reserved_quantity, 0)

    async def test_release_partially_consumed_reservation(self):
        """Test releasing a partially consumed reservation."""
        StockReservation = get_model("StockReservation")

        # Reserve 60 units
        reservations = await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=60,
        )
        reservation = reservations[0]

        # Consume 20 units
        await reservation.consume(20)

        stock_level = await get_model("StockLevel").filter(id=self.stock_level.id).first()
        await stock_level.compute_reserved_quantity()
        self.assertEqual(stock_level.reserved_quantity, 40)  # 60 - 20 consumed

        # Release the remaining
        await reservation.release()

        # Reload
        reservation = await StockReservation.filter(id=reservation.id).first()
        self.assertEqual(reservation.state, "Released")

        # Check stock level reserved_quantity is 0 (computed from reservations)
        stock_level = await get_model("StockLevel").filter(id=self.stock_level.id).first()
        await stock_level.compute_reserved_quantity()
        self.assertEqual(stock_level.reserved_quantity, 0)

    async def test_release_for_document(self):
        """Test releasing all reservations for a document."""
        StockReservation = get_model("StockReservation")

        # Create multiple reservations for the same document
        await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=20,
            origin_model="Transfer",
            origin_id=123,
        )
        await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=30,
            origin_model="Transfer",
            origin_id=123,
        )

        # Check total reserved (computed from reservations)
        stock_level = await get_model("StockLevel").filter(id=self.stock_level.id).first()
        await stock_level.compute_reserved_quantity()
        self.assertEqual(stock_level.reserved_quantity, 50)

        # Release all for document
        await StockReservation.release_for_document("Transfer", 123)

        # Check all released (computed from reservations)
        stock_level = await get_model("StockLevel").filter(id=self.stock_level.id).first()
        await stock_level.compute_reserved_quantity()
        self.assertEqual(stock_level.reserved_quantity, 0)

        reservations = await StockReservation.filter(
            origin_model="Transfer",
            origin_id=123,
        ).all()
        for r in reservations:
            self.assertEqual(r.state, "Released")

    async def test_get_available_quantity(self):
        """Test getting available quantity."""
        StockReservation = get_model("StockReservation")

        # Initially all 100 available
        available = await StockReservation.get_available_quantity(
            self.variant,
            self.stock_location,
        )
        self.assertEqual(available, 100)

        # Reserve 40
        await StockReservation.reserve_stock(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=40,
        )

        # Now 60 available
        available = await StockReservation.get_available_quantity(
            self.variant,
            self.stock_location,
        )
        self.assertEqual(available, 60)


class TestTransferReservation(TestCase):
    """Test reservation integration with Transfer workflow using TransferPlan."""

    async def setUp(self):
        """Set up test fixtures."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Warehouse = get_model("Warehouse")
        StockLevel = get_model("StockLevel")
        TransferType = get_model("TransferType")
        Location = get_model("Location")

        # Create a product
        self.product = await Product.create(
            name="Transfer Test Product",
            track_inventory=True,
            tracking="None",
        )

        # Get the default variant
        self.variant = await ProductVariant.filter(
            product=self.product,
            active=True,
        ).first()

        # Create a warehouse
        self.warehouse = await Warehouse.create(
            name="Transfer Test Warehouse",
            code="TTW",
        )
        await self.warehouse.fetch_related("location_stock")
        self.stock_location = self.warehouse.location_stock

        # Create customer location
        self.customer_location = await Location.create(
            name="Customer Location",
            location_type="Customer",
        )

        # Create initial stock
        await StockLevel.create(
            product_variant=self.variant,
            location=self.stock_location,
            quantity=100,
        )

        # Get or create delivery transfer type
        self.delivery_tt = await TransferType.filter(
            direction="Outbound",
            move_type="Delivery",
        ).first()
        if not self.delivery_tt:
            self.delivery_tt = await TransferType.create(
                name="Delivery",
                code="OUT",
                direction="Outbound",
                move_type="Delivery",
                default_source_location=self.stock_location,
            )

    async def test_transfer_confirm_creates_reservation(self):
        """Test that confirming a transfer creates reservations via plan explosion."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")
        StockLevel = get_model("StockLevel")

        # Create transfer
        transfer = await Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )

        # Add plan (not line - plans explode into lines on confirm)
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=30,
        )

        # Confirm transfer - this explodes plans into lines with reservations
        await transfer.action_confirm()

        # Check reservation created
        reservations = await StockReservation.filter(
            origin_model="Transfer",
            origin_id=transfer.id,
        ).all()

        self.assertEqual(len(reservations), 1)
        self.assertEqual(reservations[0].quantity, 30)
        self.assertEqual(reservations[0].state, "Reserved")

        # Check that TransferLine was created from plan explosion
        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].planned_qty, 30)

        # Check line has direct reservation reference
        await lines[0].fetch_related("reservation")
        self.assertIsNotNone(lines[0].reservation)
        self.assertEqual(lines[0].reservation.id, reservations[0].id)

        # Check stock level reserved (computed from reservations)
        stock_level = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        await stock_level.compute_reserved_quantity()
        self.assertEqual(stock_level.reserved_quantity, 30)

    async def test_transfer_cancel_releases_reservation(self):
        """Test that cancelling a transfer releases reservations."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        StockReservation = get_model("StockReservation")
        StockLevel = get_model("StockLevel")

        # Create and confirm transfer
        transfer = await Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=25,
        )
        await transfer.action_confirm()

        # Verify reservation exists (computed from reservations)
        stock_level = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        await stock_level.compute_reserved_quantity()
        self.assertEqual(stock_level.reserved_quantity, 25)

        # Cancel transfer
        await transfer.action_cancel()

        # Check reservation released (computed from reservations)
        stock_level = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        await stock_level.compute_reserved_quantity()
        self.assertEqual(stock_level.reserved_quantity, 0)

        reservations = await StockReservation.filter(
            origin_model="Transfer",
            origin_id=transfer.id,
        ).all()
        for r in reservations:
            self.assertEqual(r.state, "Released")

    async def test_transfer_validate_consumes_reservation(self):
        """Test that validating a transfer consumes reservations."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")
        StockLevel = get_model("StockLevel")

        # Create and confirm transfer
        transfer = await Transfer.create(
            transfer_type=self.delivery_tt,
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

        # Get the exploded line and set done quantity
        lines = await TransferLine.filter(transfer=transfer).all()
        self.assertEqual(len(lines), 1)
        line = lines[0]
        await line.update(done_qty=20)

        # Validate transfer
        await transfer.action_validate()

        # Check reservation consumed
        reservations = await StockReservation.filter(
            origin_model="Transfer",
            origin_id=transfer.id,
        ).all()

        self.assertEqual(len(reservations), 1)
        self.assertEqual(reservations[0].state, "Consumed")
        self.assertEqual(reservations[0].quantity_consumed, 20)

        # Check stock level updated (stock decreased, reserved cleared)
        stock_level = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        await stock_level.compute_reserved_quantity()
        self.assertEqual(stock_level.quantity, 80)  # 100 - 20
        self.assertEqual(stock_level.reserved_quantity, 0)

    async def test_transfer_insufficient_stock_fails(self):
        """Test that confirming with insufficient stock does a partial reservation.

        Confirmation never fails on short stock: the 100 that ARE available are always
        reserved. What the shortfall decides is the state, via the transfer type's
        reservation policy — at the default (Partial) any reservation is enough to go
        Ready, so this lands on Ready with 100 of 150 held. A Strict type would stay
        Waiting and refuse completion — see test_reservation_policy.py.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        StockReservation = get_model("StockReservation")

        # Create transfer requesting more than available
        transfer = await Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=150,  # Only 100 available
        )

        # Confirm succeeds with partial reservation - 100 reserved, goes to Ready
        await transfer.action_confirm()
        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Ready")

        # Verify partial reservation: only 100 reserved (not 150)
        reservations = await StockReservation.filter(
            origin_model="Transfer",
            origin_id=transfer.id,
        ).all()
        self.assertEqual(len(reservations), 1)
        self.assertEqual(reservations[0].quantity, 100)
        self.assertEqual(reservations[0].state, "Reserved")
