# SPDX-License-Identifier: Apache-2.0
"""
Tests for partial delivery workflows and return transfer creation/validation.

Tests partial delivery with correct stock impact, return transfer creation
from receipts and deliveries, location swapping, lot preservation in returns,
and stock restoration after return validation.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k "test_partial_delivery_and_returns"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestPartialDelivery(TestCase):
    """Test partial delivery workflows and stock impact."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="Partial Del Co")

        self.stock_location = await Location.create(
            name="PD Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="PD Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="PD Warehouse",
            code="PD-WH",
            company=self.company,
        )

        self.delivery_type = await TransferType.create(
            name="PD Deliveries",
            code="PD-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            backorder_policy="Ask",
            reservation_policy="Partial",
        )

        self.product = await Product.create(
            name="PD Product",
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

    async def test_partial_delivery_stock_level_correct(self):
        """Only done_qty reduces stock — deliver 6 of 10 → stock reduces by 6."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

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
            await line.update(done_qty=6)
        await transfer.with_ctx(create_backorder=True).action_validate()

        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        # Stock should be 100 - 6 = 94 (not 100 - 10)
        self.assertAlmostEqual(stock.quantity, 94.0, places=2)

    async def test_mixed_lines_partial(self):
        """Two product lines: one fully done, one partial → backorder for partial."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")

        # Create second product
        product2 = await Product.create(
            name="PD Product 2",
            track_inventory=True,
            tracking="None",
        )
        variant2 = await ProductVariant.filter(product=product2).first()

        await StockLevel.update_quantity(
            product_variant=variant2,
            location=self.stock_location,
            quantity_change=50,
        )

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )

        # Plan 1: 5 units of product 1
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=5,
        )
        # Plan 2: 8 units of product 2
        await TransferPlan.create(
            transfer=transfer,
            product_variant=variant2,
            quantity=8,
        )

        await transfer.action_confirm()

        # Fully deliver product 1 (5/5), partially deliver product 2 (3/8)
        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.fetch_related("product_variant")
            if line.product_variant.id == self.variant.id:
                await line.update(done_qty=5)  # full
            else:
                await line.update(done_qty=3)  # partial

        await transfer.with_ctx(create_backorder=True).action_validate()

        # Backorder should exist for remaining product 2 qty
        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)

        # Backorder should have plan for 5 remaining of product 2
        bo_plans = await TransferPlan.filter(transfer=backorder).all()
        self.assertEqual(len(bo_plans), 1)
        await bo_plans[0].fetch_related("product_variant")
        self.assertEqual(bo_plans[0].product_variant.id, variant2.id)
        self.assertAlmostEqual(bo_plans[0].quantity, 5.0, places=2)


class TestReturnTransfer(TestCase):
    """Test return transfer creation and validation."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="Return Co")

        self.supplier_location = await Location.create(
            name="Ret Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="Ret Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="Ret Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="Ret Warehouse",
            code="RET-WH",
            company=self.company,
        )

        self.receipt_type = await TransferType.create(
            name="Ret Receipts",
            code="RET-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
        )

        self.delivery_type = await TransferType.create(
            name="Ret Deliveries",
            code="RET-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="Partial",
        )

        self.product = await Product.create(
            name="Return Product",
            track_inventory=True,
            tracking="None",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Pre-stock
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=100,
        )

    async def _do_receipt(self, qty):
        """Helper: create, confirm, validate a receipt."""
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
            quantity=qty,
        )
        await transfer.action_confirm()
        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(done_qty=qty)
        await transfer.action_validate()
        return await Transfer.filter(id=transfer.id).first()

    async def _do_delivery(self, qty):
        """Helper: create, confirm, validate a delivery."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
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
        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()
        return await Transfer.filter(id=transfer.id).first()

    async def test_create_return_from_receipt(self):
        """Return a done receipt → creates return transfer."""
        receipt = await self._do_receipt(20)
        return_transfer = await receipt.create_return_transfer()

        self.assertIsNotNone(return_transfer)
        self.assertTrue(return_transfer.is_return)

    async def test_create_return_from_delivery(self):
        """Return a done delivery → creates return transfer."""
        delivery = await self._do_delivery(15)
        return_transfer = await delivery.create_return_transfer()

        self.assertIsNotNone(return_transfer)
        self.assertTrue(return_transfer.is_return)

    async def test_return_has_swapped_locations(self):
        """Return source = original dest, return dest = original source."""
        delivery = await self._do_delivery(10)

        original_source = delivery.source_location
        original_dest = delivery.dest_location

        return_transfer = await delivery.create_return_transfer()

        # Source and dest should be swapped
        self.assertEqual(return_transfer.source_location, original_dest)
        self.assertEqual(return_transfer.dest_location, original_source)

    async def test_return_is_flagged(self):
        """Return transfer has is_return=True."""
        Transfer = get_model("Transfer")
        delivery = await self._do_delivery(10)
        return_transfer = await delivery.create_return_transfer()

        self.assertTrue(return_transfer.is_return)
        await return_transfer.fetch_related("return_transfer")
        self.assertEqual(return_transfer.return_transfer.id, delivery.id)

    async def test_return_from_receipt_has_correct_plans(self):
        """Return from a receipt creates plans with correct quantities."""
        TransferPlan = get_model("TransferPlan")

        receipt = await self._do_receipt(20)
        return_transfer = await receipt.create_return_transfer()

        # Return should have plans matching the done_qty of the original
        plans = await TransferPlan.filter(transfer=return_transfer).all()
        self.assertGreaterEqual(len(plans), 1)
        total_qty = sum(p.quantity for p in plans)
        self.assertAlmostEqual(total_qty, 20.0, places=2)

    async def test_cannot_return_non_done_transfer(self):
        """Return from Draft/Waiting/Ready raises UserError."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=5,
        )

        # Draft state
        with self.assertRaises(UserError):
            await transfer.action_create_return()

        # Confirmed state
        await transfer.action_confirm()
        with self.assertRaises(UserError):
            await transfer.action_create_return()

    # -- one transfer, several returns (issue #209) ---------------------------------------
    # A return from a customer reserves nothing, so before the cap a delivery could be
    # returned again and again, each return adding stock that never existed.

    async def _complete(self, transfer, done=None):
        """Confirm (if still draft) and validate `transfer`, every line done, or `done`."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        transfer = await Transfer.filter(id=transfer.id).first()
        if transfer.state == "Draft":
            await transfer.action_confirm()
        for line in await TransferLine.filter(transfer=transfer).all():
            await line.update(done_qty=line.planned_qty if done is None else done)
        transfer = await Transfer.filter(id=transfer.id).first()
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()
        return await Transfer.filter(id=transfer.id).first()

    async def _on_hand(self):
        StockLevel = get_model("StockLevel")
        level = await StockLevel.filter(
            product_variant=self.variant, location=self.stock_location
        ).first()
        return level.quantity if level else 0.0

    async def _set_plan_quantity(self, transfer, quantity):
        plan = await get_model("TransferPlan").filter(transfer=transfer).first()
        await plan.update(quantity=quantity)

    async def test_a_returned_delivery_cannot_be_returned_again(self):
        delivery = await self._do_delivery(10)
        await self._complete(await delivery.create_return_transfer())
        self.assertAlmostEqual(await self._on_hand(), 100.0)

        with self.assertRaises(UserError):
            await delivery.create_return_transfer()
        self.assertAlmostEqual(await self._on_hand(), 100.0)

    async def test_a_second_return_offers_only_what_is_left(self):
        TransferPlan = get_model("TransferPlan")
        delivery = await self._do_delivery(10)
        first = await delivery.create_return_transfer()
        await self._set_plan_quantity(first, 4)
        await self._complete(first)

        second = await delivery.create_return_transfer()
        plans = await TransferPlan.filter(transfer=second).all()
        self.assertAlmostEqual(sum(p.quantity for p in plans), 6.0)
        await self._complete(second)
        self.assertAlmostEqual(await self._on_hand(), 100.0)

    async def test_an_open_return_counts_against_the_next(self):
        delivery = await self._do_delivery(10)
        await delivery.create_return_transfer()  # still a draft
        with self.assertRaises(UserError):
            await delivery.create_return_transfer()

    async def test_a_cancelled_return_frees_its_quantity(self):
        TransferPlan = get_model("TransferPlan")
        delivery = await self._do_delivery(10)
        first = await delivery.create_return_transfer()
        await first.action_cancel()

        second = await delivery.create_return_transfer()
        plans = await TransferPlan.filter(transfer=second).all()
        self.assertAlmostEqual(sum(p.quantity for p in plans), 10.0)

    async def test_raising_a_draft_return_past_what_is_left_is_refused_at_confirm(self):
        delivery = await self._do_delivery(10)
        first = await delivery.create_return_transfer()
        await self._set_plan_quantity(first, 4)
        second = await delivery.create_return_transfer()  # offered the other 6
        await self._set_plan_quantity(second, 8)
        with self.assertRaises(UserError):
            await second.action_confirm()

    async def test_a_done_quantity_past_what_is_left_is_refused_at_validation(self):
        delivery = await self._do_delivery(10)
        ret = await delivery.create_return_transfer()
        with self.assertRaises(UserError):
            await self._complete(ret, done=12)
        self.assertAlmostEqual(await self._on_hand(), 90.0)

    async def test_a_partly_validated_return_and_its_backorder_add_up(self):
        Transfer = get_model("Transfer")
        delivery = await self._do_delivery(10)
        ret = await delivery.create_return_transfer()
        await self._complete(ret, done=6)
        remainder = await Transfer.filter(return_transfer=delivery.id, state__nin=["Done", "Cancelled"]).first()
        self.assertIsNotNone(remainder, "the undelivered 4 stay on a backorder of the return")

        # The 6 returned plus the 4 still on the backorder are all 10 the delivery moved.
        with self.assertRaises(UserError):
            await delivery.create_return_transfer()
        await self._complete(remainder)
        self.assertAlmostEqual(await self._on_hand(), 100.0)


class TestReturnWithLots(TestCase):
    """Test return transfers preserve lot information."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="Return Lot Co")

        self.supplier_location = await Location.create(
            name="Ret Lot Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="Ret Lot Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="Ret Lot Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="Ret Lot WH",
            code="RETL",
            company=self.company,
        )

        self.delivery_type = await TransferType.create(
            name="Ret Lot Del",
            code="RETL-O",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="Partial",
        )

        self.product = await Product.create(
            name="Ret Lot Product",
            track_inventory=True,
            tracking="Lot",
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.lot = await Lot.create(
            name="LOT-RET-001",
            product=self.product,
            lot_type="Lot",
        )

        # Pre-stock with lot
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=50,
            lot=self.lot,
        )

    async def test_return_preserves_lot(self):
        """Lot from original transfer preserved in return plans."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        # Create and validate delivery with lot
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
            lot=self.lot,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()

        # Create return
        return_transfer = await transfer.create_return_transfer()

        # Return plans should have the same lot
        ret_plans = await TransferPlan.filter(transfer=return_transfer).all()
        self.assertGreaterEqual(len(ret_plans), 1)

        for plan in ret_plans:
            await plan.fetch_related("lot")
            self.assertIsNotNone(plan.lot)
            self.assertEqual(plan.lot.id, self.lot.id)
