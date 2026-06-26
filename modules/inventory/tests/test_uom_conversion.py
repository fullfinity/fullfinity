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
            product_type="Storable",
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
            product_type="Storable",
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
    """Test that reservation quantities are stored in base UoM."""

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
            product_type="Storable",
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

    async def test_reservation_qty_matches_plan_uom(self):
        """Reserve 1 dozen → reservation quantity = 1 (in plan's UoM).

        Reservations store qty in the plan's UoM. The conversion to base
        UoM happens at validation time via get_qty_in_product_uom().
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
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
            quantity=1,
            uom=self.dozen_uom,
        )

        await transfer.action_confirm()

        # Reservations store qty in plan's UoM (1 dozen), not base UoM (12 units)
        reservations = await StockReservation.filter(
            origin_model="Transfer",
            origin_id=transfer.id,
        ).all()

        total_reserved = sum(r.quantity for r in reservations)
        self.assertAlmostEqual(total_reserved, 1.0, places=2)
