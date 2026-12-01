# SPDX-License-Identifier: Apache-2.0
"""
Tests for UoM conversion logic and how it flows through transfers.

Tests pure UoM math (convert, convert_to_base, convert_from_base, rounding,
compatibility), receipt with non-base UoM, delivery with non-base UoM,
and reservation quantities in base UoM.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k "test_uom"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestUoMConversion(TestCase):
    """Test pure UoM conversion math."""

    async def setUp(self):
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")

        # Get existing Units category + Unit UoM
        self.units_category = await UoMCategory.filter(name="Units").first()
        self.unit_uom = await UoM.filter(identifier="uom_unit").first()

        # Create Dozen (factor=12: 1 dozen = 12 units)
        self.dozen_uom = await UoM.create(
            name="Dozen",
            category=self.units_category,
            factor=12.0,
            is_base_uom=False,
            rounding=0.001,
        )

        # Create Half-Dozen (factor=6: 1 half-dozen = 6 units)
        self.half_dozen_uom = await UoM.create(
            name="Half-Dozen",
            category=self.units_category,
            factor=6.0,
            is_base_uom=False,
            rounding=0.001,
        )

        # Get existing Weight category + kg UoM
        self.weight_category = await UoMCategory.filter(name="Weight").first()
        self.kg_uom = await UoM.filter(identifier="uom_kg").first()

    async def test_convert_units_to_dozen(self):
        """24 units → 2 dozen."""
        result = await self.unit_uom.convert(24, self.dozen_uom)
        self.assertAlmostEqual(result, 2.0, places=3)

    async def test_convert_dozen_to_units(self):
        """3 dozen → 36 units."""
        result = await self.dozen_uom.convert(3, self.unit_uom)
        self.assertAlmostEqual(result, 36.0, places=3)

    async def test_convert_same_uom(self):
        """10 units → 10 units (identity)."""
        result = await self.unit_uom.convert(10, self.unit_uom)
        self.assertAlmostEqual(result, 10.0, places=3)

    async def test_convert_incompatible_categories_raises(self):
        """Units → kg raises UserError."""
        with self.assertRaises(UserError):
            await self.unit_uom.convert(5, self.kg_uom)

    async def test_convert_rounding(self):
        """7 units / 12 = 0.583 dozen (rounding precision test)."""
        result = await self.unit_uom.convert(7, self.dozen_uom)
        self.assertAlmostEqual(result, 0.583, places=3)

    async def test_is_compatible_same_category(self):
        """Units and Dozen are in the same category → compatible."""
        result = await self.unit_uom.is_compatible(self.dozen_uom)
        self.assertTrue(result)

    async def test_is_compatible_different_category(self):
        """Units and kg are in different categories → not compatible."""
        result = await self.unit_uom.is_compatible(self.kg_uom)
        self.assertFalse(result)

    async def test_convert_to_base(self):
        """2 dozen → 24 units via convert_to_base."""
        result = self.dozen_uom.convert_to_base(2)
        self.assertAlmostEqual(result, 24.0, places=3)

    async def test_convert_from_base(self):
        """36 units → 3 dozen via convert_from_base."""
        result = self.dozen_uom.convert_from_base(36)
        self.assertAlmostEqual(result, 3.0, places=3)

    async def test_convert_between_non_base_uoms(self):
        """2 dozen → 4 half-dozen (non-base to non-base via base)."""
        result = await self.dozen_uom.convert(2, self.half_dozen_uom)
        self.assertAlmostEqual(result, 4.0, places=3)


class TestUoMInReceipt(TestCase):
    """Test receipt with non-base UoM creates correct stock levels."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        Company = get_model("Company")

        self.company = await Company.create(name="UoM Receipt Co")

        self.supplier_location = await Location.create(
            name="UoM Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="UoM Stock",
            location_type="Storage",
        )
        self.warehouse = await Warehouse.create(
            name="UoM Receipt WH",
            code="UOM-R",
            company=self.company,
        )
        self.receipt_type = await TransferType.create(
            name="UoM Receipts",
            code="UOM-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_location,
            default_dest_location=self.stock_location,
        )

        # Get Units category + Unit UoM
        units_category = await UoMCategory.filter(name="Units").first()
        self.unit_uom = await UoM.filter(identifier="uom_unit").first()

        # Create Dozen UoM
        self.dozen_uom = await UoM.create(
            name="Dozen Receipt",
            category=units_category,
            factor=12.0,
            is_base_uom=False,
            rounding=0.001,
        )

        # Product with base UoM = Unit
        self.product = await Product.create(
            name="UoM Receipt Product",
            track_inventory=True,
            tracking="None",
            uom=self.unit_uom,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

    async def test_receipt_in_dozen_creates_stock_in_units(self):
        """Receive 2 dozen → stock level = 24 units."""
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
            quantity=2,
            uom=self.dozen_uom,
        )

        await transfer.action_confirm()

        # Set done_qty on the line
        line = await TransferLine.filter(transfer=transfer).first()
        self.assertIsNotNone(line)
        await line.update(done_qty=2)

        await transfer.action_validate()

        # Stock should be 24 units (2 dozen * 12 = 24)
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 24.0, places=2)

    async def test_receipt_in_half_qty_dozen(self):
        """Receive 0.5 dozen → stock level = 6 units."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")
        UoMCategory = get_model("UoMCategory")
        UoM = get_model("UoM")

        transfer = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_location,
            dest_location=self.stock_location,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.variant,
            quantity=0.5,
            uom=self.dozen_uom,
        )

        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        self.assertIsNotNone(line)
        await line.update(done_qty=0.5)

        await transfer.action_validate()

        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 6.0, places=2)


class TestUoMInDelivery(TestCase):
    """Test delivery with non-base UoM reduces stock correctly."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        Company = get_model("Company")

        self.company = await Company.create(name="UoM Delivery Co")

        self.stock_location = await Location.create(
            name="UoM Delivery Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="UoM Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="UoM Delivery WH",
            code="UOM-D",
            company=self.company,
        )
        self.delivery_type = await TransferType.create(
            name="UoM Deliveries",
            code="UOM-OUT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="Partial",
        )

        # UoMs
        units_category = await UoMCategory.filter(name="Units").first()
        self.unit_uom = await UoM.filter(identifier="uom_unit").first()
        self.dozen_uom = await UoM.create(
            name="Dozen Delivery",
            category=units_category,
            factor=12.0,
            is_base_uom=False,
            rounding=0.001,
        )

        # Product with base UoM = Unit
        self.product = await Product.create(
            name="UoM Delivery Product",
            track_inventory=True,
            tracking="None",
            uom=self.unit_uom,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Pre-stock 48 units
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=48,
        )

    async def test_delivery_in_dozen_reduces_stock_in_units(self):
        """Stock 48 units, deliver 2 dozen → stock = 24 units."""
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
            quantity=2,
            uom=self.dozen_uom,
        )

        await transfer.action_confirm()

        # Set done_qty on lines
        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)

        await transfer.action_validate()

        # Stock should be reduced by 24 (2 dozen * 12)
        stock = await StockLevel.filter(
            product_variant=self.variant,
            location=self.stock_location,
        ).first()
        self.assertIsNotNone(stock)
        self.assertAlmostEqual(stock.quantity, 24.0, places=2)

    async def test_delivery_uom_line_conversion(self):
        """Verify get_qty_in_product_uom converts correctly."""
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
            quantity=3,
            uom=self.dozen_uom,
        )

        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        self.assertIsNotNone(line)
        await line.update(done_qty=3)

        # get_qty_in_product_uom should convert 3 dozen → 36 units
        converted_qty = await line.get_qty_in_product_uom()
        self.assertAlmostEqual(converted_qty, 36.0, places=2)


class TestUoMInReservation(TestCase):
    """Reserving for demand expressed in a different UoM than the product is stocked in.

    Two units meet here: stock is counted in the VARIANT's UoM (StockLevel,
    StockReservation) and demand in the PLAN's (TransferPlan.quantity, and the
    planned_qty of the lines it explodes into). Each figure has to be reported in its
    own unit, and converted — never passed through — when it crosses over.
    """

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")
        Company = get_model("Company")

        self.company = await Company.create(name="UoM Reservation Co")

        self.stock_location = await Location.create(
            name="UoM Reservation Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="UoM Reservation Customer",
            location_type="Customer",
        )
        self.warehouse = await Warehouse.create(
            name="UoM Reservation WH",
            code="UOM-RV",
            company=self.company,
        )
        self.delivery_type = await TransferType.create(
            name="UoM Reservation Del",
            code="UOM-RES",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
        )

        # UoMs
        units_category = await UoMCategory.filter(name="Units").first()
        self.unit_uom = await UoM.filter(identifier="uom_unit").first()
        self.dozen_uom = await UoM.create(
            name="Dozen Reservation",
            category=units_category,
            factor=12.0,
            is_base_uom=False,
            rounding=0.001,
        )

        # Product + stock
        self.product = await Product.create(
            name="UoM Reservation Product",
            track_inventory=True,
            tracking="None",
            uom=self.unit_uom,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        # Pre-stock 100 units
        await StockLevel.update_quantity(
            product_variant=self.variant,
            location=self.stock_location,
            quantity_change=100,
        )

    async def _confirm_demand(self, qty, uom):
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
            quantity=qty,
            uom=uom,
        )
        await transfer.action_confirm()
        return transfer

    async def _reserved_units(self, transfer):
        StockReservation = get_model("StockReservation")
        reservations = await StockReservation.filter(
            origin_model="Transfer",
            origin_id=transfer.id,
        ).all()
        return sum(r.quantity for r in reservations)

    async def test_reservation_qty_is_in_the_variants_uom(self):
        """Reserve 1 dozen of a product stocked in Units → 12 units held.

        A reservation is a claim on stock levels, which are counted in the variant's
        own UoM — and `StockReservation.uom` is a related_field onto it, so the row
        says as much. Storing the demand figure (1) instead reserved a twelfth of what
        the pick owed.
        """
        transfer = await self._confirm_demand(1, self.dozen_uom)

        self.assertAlmostEqual(await self._reserved_units(transfer), 12.0, places=2)

    async def test_reservation_leaves_the_right_stock_available(self):
        """100 units on hand, 1 dozen claimed → 12 reserved, 88 free.

        The figure other orders read when deciding what they can promise. Holding 1
        made 99 units look free when only 88 were, so two orders could both be
        promised the same goods.
        """
        StockLevel = get_model("StockLevel")

        await self._confirm_demand(1, self.dozen_uom)

        level = await StockLevel.filter(
            product_variant=self.variant.id, location=self.stock_location.id
        ).first()
        await level.compute_reserved_quantity()
        await level.compute_available_quantity()
        self.assertAlmostEqual(level.reserved_quantity, 12.0, places=2)
        self.assertAlmostEqual(level.available_quantity, 88.0, places=2)

    async def test_line_reports_the_reservation_in_the_lines_uom(self):
        """The line is labelled in dozens, so it must read 1 — not 12."""
        TransferLine = get_model("TransferLine")

        transfer = await self._confirm_demand(1, self.dozen_uom)

        lines = await TransferLine.filter(transfer=transfer.id).all()
        self.assertAlmostEqual(sum(line.planned_qty for line in lines), 1.0, places=2)

    async def test_short_demand_in_dozens_reports_a_real_shortfall(self):
        """10 dozen (120 units) wanted, 100 units on hand: 1 2/3 dozen short.

        Reserving 10 units for it left the plan reporting no shortfall at all — which
        is what suppressed MTO procurement and let the pick claim it was covered.
        """
        TransferPlan = get_model("TransferPlan")

        transfer = await self._confirm_demand(10, self.dozen_uom)

        self.assertAlmostEqual(await self._reserved_units(transfer), 100.0, places=2)
        plan = await TransferPlan.filter(transfer=transfer.id).first()
        await plan.compute_line_totals()
        # 100 units on hand = 8 1/3 dozen; 10 dozen demanded leaves 1 2/3 unheld. Read from
        # `unreserved_quantity`: every unit has a line now, so `shortfall` — which asks
        # whether a ROW exists — is zero here and says nothing about stock.
        self.assertAlmostEqual(plan.unreserved_quantity, 10 - (100 / 12), places=2)

    async def test_strict_delivery_short_in_dozens_stays_waiting(self):
        """A Strict pick must not go Ready on a twelfth of the goods.

        Strict means every line fully reserved. With the shortfall netting to zero it
        read as fully covered and went Ready holding 10 units of a 120-unit promise.
        (The default Partial policy legitimately goes Ready on what it has — this is
        the policy where Ready is a claim of completeness.)
        """
        Transfer = get_model("Transfer")
        TransferType = get_model("TransferType")

        strict_type = await TransferType.create(
            name="UoM Reservation Strict",
            code="UOM-STRICT",
            direction="Outbound",
            move_type="Delivery",
            warehouse=self.warehouse,
            default_source_location=self.stock_location,
            default_dest_location=self.customer_location,
            reservation_policy="Strict",
        )
        self.delivery_type = strict_type

        transfer = await self._confirm_demand(10, self.dozen_uom)

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Waiting")
        self.assertFalse(transfer.is_fully_reserved)
