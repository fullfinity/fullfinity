# SPDX-License-Identifier: Apache-2.0
"""
Tests for Transfer action methods: reserve, unreserve, and return.

Tests:
- action_reserve_stock (state validation)
- action_unreserve_stock (state validation, receipt rejection)
- action_create_return (state validation, return transfer creation)

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k "test_transfer_actions"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TransferActionsTestBase(TestCase):
    """Base class with shared setup for transfer action tests."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        Location = get_model("Location")

        cls.warehouse = await Warehouse.filter().first()
        if not cls.warehouse:
            return

        await cls.warehouse.fetch_related("location_stock", "location_output", "location_input")
        cls.stock_location = cls.warehouse.location_stock
        # output_location may be None for single-step warehouses
        cls.output_location = cls.warehouse.location_output or cls.stock_location
        cls.input_location = cls.warehouse.location_input

        # Get supplier location
        cls.supplier_location = await Location.filter(location_type__eq="Supplier").first()

        # Get delivery and receipt transfer types
        cls.delivery_type = await TransferType.filter(move_type__eq="Delivery").first()
        cls.receipt_type = await TransferType.filter(move_type__eq="Receipt").first()

        cls.product = await Product.create(
            name="Transfer Action Test Product",
            track_inventory=True,
        )
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()


class TestReserveStockValidation(TransferActionsTestBase):
    """Test action_reserve_stock state validation."""

    async def test_reserve_stock_draft_raises(self):
        """Cannot reserve stock for draft transfers."""
        Transfer = get_model("Transfer")
        if not self.warehouse or not self.delivery_type or not self.variant or not self.stock_location:
            self.skipTest("missing warehouse/delivery type/variant/stock location fixture")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type.id,
            warehouse=self.warehouse.id,
            source_location=self.stock_location.id,
            dest_location=self.output_location.id,
        )

        with self.assertRaises(UserError):
            await transfer.action_reserve_stock()

    async def test_reserve_stock_cancelled_raises(self):
        """Cannot reserve stock for cancelled transfers."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        if not self.warehouse or not self.delivery_type or not self.variant or not self.stock_location:
            self.skipTest("missing warehouse/delivery type/variant/stock location fixture")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type.id,
            warehouse=self.warehouse.id,
            source_location=self.stock_location.id,
            dest_location=self.output_location.id,
        )
        await TransferPlan.create(
            transfer=transfer.id,
            product_variant=self.variant.id,
            quantity=5,
        )
        await transfer.action_confirm()
        await transfer.action_cancel()

        with self.assertRaises(UserError):
            await transfer.action_reserve_stock()


class TestUnreserveStockValidation(TransferActionsTestBase):
    """Test action_unreserve_stock state validation."""

    async def test_unreserve_stock_draft_raises(self):
        """Cannot unreserve stock for draft transfers."""
        Transfer = get_model("Transfer")
        if not self.warehouse or not self.delivery_type or not self.variant or not self.stock_location:
            self.skipTest("missing warehouse/delivery type/variant/stock location fixture")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type.id,
            warehouse=self.warehouse.id,
            source_location=self.stock_location.id,
            dest_location=self.output_location.id,
        )

        with self.assertRaises(UserError):
            await transfer.action_unreserve_stock()

    async def test_unreserve_receipt_raises(self):
        """Cannot unreserve stock for receipt transfers."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        if not self.warehouse or not self.receipt_type or not self.variant or not self.stock_location:
            self.skipTest("missing warehouse/receipt type/variant/stock location fixture")

        src = self.input_location.id if self.input_location else self.stock_location.id
        transfer = await Transfer.create(
            transfer_type=self.receipt_type.id,
            warehouse=self.warehouse.id,
            source_location=src,
            dest_location=self.stock_location.id,
        )
        await TransferPlan.create(
            transfer=transfer.id,
            product_variant=self.variant.id,
            quantity=5,
        )
        await transfer.action_confirm()

        with self.assertRaises(UserError):
            await transfer.action_unreserve_stock()


class TestCreateReturn(TransferActionsTestBase):
    """Test action_create_return."""

    async def test_create_return_draft_raises(self):
        """Cannot create return for draft transfers."""
        Transfer = get_model("Transfer")
        if not self.warehouse or not self.delivery_type or not self.variant or not self.stock_location:
            self.skipTest("missing warehouse/delivery type/variant/stock location fixture")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type.id,
            warehouse=self.warehouse.id,
            source_location=self.stock_location.id,
            dest_location=self.output_location.id,
        )

        with self.assertRaises(UserError):
            await transfer.action_create_return()

    async def test_create_return_waiting_raises(self):
        """Cannot create return for waiting transfers."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        if not self.warehouse or not self.delivery_type or not self.variant or not self.stock_location:
            self.skipTest("missing warehouse/delivery type/variant/stock location fixture")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type.id,
            warehouse=self.warehouse.id,
            source_location=self.stock_location.id,
            dest_location=self.output_location.id,
        )
        await TransferPlan.create(
            transfer=transfer.id,
            product_variant=self.variant.id,
            quantity=5,
        )
        await transfer.action_confirm()

        with self.assertRaises(UserError):
            await transfer.action_create_return()

    async def test_create_return_done_receipt(self):
        """Test creating a return from a validated receipt transfer."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        if not self.warehouse or not self.receipt_type or not self.variant or not self.stock_location:
            self.skipTest("missing warehouse/receipt type/variant/stock location fixture")
        if not self.supplier_location:
            self.skipTest("no supplier location fixture")

        # Create receipt transfer
        transfer = await Transfer.create(
            transfer_type=self.receipt_type.id,
            warehouse=self.warehouse.id,
            source_location=self.supplier_location.id,
            dest_location=self.stock_location.id,
        )
        plan = await TransferPlan.create(
            transfer=transfer.id,
            product_variant=self.variant.id,
            quantity=10,
        )
        await transfer.action_confirm()

        # For receipts, create lines manually and validate
        await TransferLine.create(
            transfer=transfer.id,
            transfer_plan=plan.id,
            product_variant=self.variant.id,
            planned_qty=10,
            done_qty=10,
            source_location=self.supplier_location.id,
            dest_location=self.stock_location.id,
        )
        await transfer.action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

        # Now create return
        return_transfer = await transfer.create_return_transfer()
        self.assertIsNotNone(return_transfer)
        self.assertTrue(return_transfer.is_return)
        self.assertEqual(return_transfer.origin, transfer.name)
