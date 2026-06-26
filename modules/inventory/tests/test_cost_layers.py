"""
Cost Layer Tests

Tests for:
- Cost layer creation
- Immutability (no update/delete)
- Total cost computation (quantity * unit_cost)
- FIFO/LIFO/FEFO ordering
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestCostLayerCreation(TestCase):
    """Test cost layer creation."""

    async def test_create_cost_layer(self):
        """Test creating a basic cost layer."""
        CostLayer = get_model("CostLayer")
        ProductVariant = get_model("ProductVariant")

        variant = await ProductVariant.filter().first()
        if not variant:
            self.skipTest("no product variant fixture")

        layer = await CostLayer.create(
            product_variant=variant,
            quantity=10.0,
            remaining_qty=10.0,
            unit_cost=25.0,
            move_type="Receipt",
        )
        self.assertIsNotNone(layer.id)
        self.assertAlmostEqual(float(layer.quantity), 10.0, places=2)

    async def test_total_cost_computed(self):
        """Test that total_cost = quantity * unit_cost."""
        CostLayer = get_model("CostLayer")
        ProductVariant = get_model("ProductVariant")

        variant = await ProductVariant.filter().first()
        if not variant:
            self.skipTest("no product variant fixture")

        layer = await CostLayer.create(
            product_variant=variant,
            quantity=10.0,
            remaining_qty=10.0,
            unit_cost=25.0,
            move_type="Receipt",
        )
        self.assertAlmostEqual(float(layer.total_cost), 250.0, places=2)


class TestCostLayerImmutability(TestCase):
    """Test that cost layers cannot be modified after creation."""

    async def test_update_raises_error(self):
        """Test that updating a cost layer raises UserError."""
        CostLayer = get_model("CostLayer")
        ProductVariant = get_model("ProductVariant")

        variant = await ProductVariant.filter().first()
        if not variant:
            self.skipTest("no product variant fixture")

        layer = await CostLayer.create(
            product_variant=variant,
            quantity=5.0,
            remaining_qty=5.0,
            unit_cost=10.0,
            move_type="Receipt",
        )

        with self.assertRaises(UserError):
            await layer.update(unit_cost=20.0)

    async def test_delete_raises_error(self):
        """Test that deleting a cost layer raises UserError."""
        CostLayer = get_model("CostLayer")
        ProductVariant = get_model("ProductVariant")

        variant = await ProductVariant.filter().first()
        if not variant:
            self.skipTest("no product variant fixture")

        layer = await CostLayer.create(
            product_variant=variant,
            quantity=5.0,
            remaining_qty=5.0,
            unit_cost=10.0,
            move_type="Receipt",
        )

        with self.assertRaises(UserError):
            await layer.delete()


class TestCostLayerMoveTypes(TestCase):
    """Test cost layers for different move types."""

    async def test_receipt_layer(self):
        """Test creating a receipt (incoming) cost layer."""
        CostLayer = get_model("CostLayer")
        ProductVariant = get_model("ProductVariant")

        variant = await ProductVariant.filter().first()
        if not variant:
            self.skipTest("no product variant fixture")

        layer = await CostLayer.create(
            product_variant=variant,
            quantity=100.0,
            remaining_qty=100.0,
            unit_cost=5.0,
            move_type="Receipt",
        )
        self.assertEqual(layer.move_type, "Receipt")
        self.assertAlmostEqual(float(layer.total_cost), 500.0, places=2)

    async def test_delivery_layer_negative(self):
        """Test creating a delivery (outgoing) cost layer with negative quantity."""
        CostLayer = get_model("CostLayer")
        ProductVariant = get_model("ProductVariant")

        variant = await ProductVariant.filter().first()
        if not variant:
            self.skipTest("no product variant fixture")

        layer = await CostLayer.create(
            product_variant=variant,
            quantity=-10.0,
            remaining_qty=0.0,
            unit_cost=5.0,
            move_type="Delivery",
        )
        self.assertEqual(layer.move_type, "Delivery")
        self.assertAlmostEqual(float(layer.total_cost), -50.0, places=2)

    async def test_adjustment_layer(self):
        """Test creating an adjustment cost layer."""
        CostLayer = get_model("CostLayer")
        ProductVariant = get_model("ProductVariant")

        variant = await ProductVariant.filter().first()
        if not variant:
            self.skipTest("no product variant fixture")

        layer = await CostLayer.create(
            product_variant=variant,
            quantity=5.0,
            remaining_qty=5.0,
            unit_cost=15.0,
            move_type="Adjustment",
        )
        self.assertEqual(layer.move_type, "Adjustment")

    async def test_scrap_layer(self):
        """Test creating a scrap cost layer."""
        CostLayer = get_model("CostLayer")
        ProductVariant = get_model("ProductVariant")

        variant = await ProductVariant.filter().first()
        if not variant:
            self.skipTest("no product variant fixture")

        layer = await CostLayer.create(
            product_variant=variant,
            quantity=-2.0,
            remaining_qty=0.0,
            unit_cost=25.0,
            move_type="Scrap",
        )
        self.assertEqual(layer.move_type, "Scrap")


class TestPerLotFIFOCosting(TestCase):
    """Per-lot FIFO costing: delivering a specific lot consumes only that lot's cost layers.

    Without the lot filter in create_layers_for_move, FIFO would consume the
    oldest layers regardless of lot, producing incorrect COGS when lots have
    different purchase prices.
    """

    async def setUp(self):
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        Lot = get_model("Lot")

        # FIFO category
        self.category = await ProductCategory.create(
            name="FIFO Lot Category",
            costing_method="FIFO",
        )
        self.supplier_location = await Location.create(
            name="PLC Supplier",
            location_type="Supplier",
        )
        self.stock_location = await Location.create(
            name="PLC Stock",
            location_type="Storage",
        )
        self.customer_location = await Location.create(
            name="PLC Customer",
            location_type="Customer",
        )

        self.product = await Product.create(
            name="PLC Lot Product",
            product_type="Storable",
            tracking="Lot",
            category=self.category,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.lot_001 = await Lot.create(name="PLC-LOT-001", product=self.product, lot_type="Lot")
        self.lot_002 = await Lot.create(name="PLC-LOT-002", product=self.product, lot_type="Lot")

    async def _receipt(self, lot, qty, unit_cost):
        TransferMove = get_model("TransferMove")
        return await TransferMove.record(
            product_variant=self.variant,
            quantity=qty,
            dest_location=self.stock_location,
            move_type="Receipt",
            lot=lot,
            unit_cost=unit_cost,
            origin="TEST",
        )

    async def _delivery(self, lot, qty):
        TransferMove = get_model("TransferMove")
        return await TransferMove.record(
            product_variant=self.variant,
            quantity=qty,
            source_location=self.stock_location,
            dest_location=self.customer_location,
            move_type="Delivery",
            lot=lot,
            origin="TEST",
        )

    async def test_delivery_of_lot_002_uses_lot_002_cost(self):
        """Delivering LOT-002 charges LOT-002's cost, not LOT-001's lower cost."""
        CostLayer = get_model("CostLayer")

        # LOT-001 received first at $5, LOT-002 received second at $8
        await self._receipt(self.lot_001, 10, unit_cost=5.0)
        await self._receipt(self.lot_002, 10, unit_cost=8.0)

        # Deliver 10 units of LOT-002 specifically
        delivery_move = await self._delivery(self.lot_002, 10)

        # The outgoing layer should be priced at $8, not $5
        outgoing = await CostLayer.filter(
            transfer_move=delivery_move,
            quantity__lt=0,
        ).first()
        self.assertIsNotNone(outgoing)
        self.assertAlmostEqual(float(outgoing.unit_cost), 8.0, places=2)
        self.assertAlmostEqual(float(outgoing.total_cost), -80.0, places=2)

    async def test_delivery_of_lot_001_uses_lot_001_cost(self):
        """Delivering LOT-001 charges LOT-001's cost."""
        CostLayer = get_model("CostLayer")

        await self._receipt(self.lot_001, 10, unit_cost=5.0)
        await self._receipt(self.lot_002, 10, unit_cost=8.0)

        delivery_move = await self._delivery(self.lot_001, 10)

        outgoing = await CostLayer.filter(
            transfer_move=delivery_move,
            quantity__lt=0,
        ).first()
        self.assertIsNotNone(outgoing)
        self.assertAlmostEqual(float(outgoing.unit_cost), 5.0, places=2)
        self.assertAlmostEqual(float(outgoing.total_cost), -50.0, places=2)

    async def test_lot_001_layers_unaffected_by_lot_002_delivery(self):
        """Delivering LOT-002 leaves LOT-001's cost layers fully available."""
        CostLayer = get_model("CostLayer")

        await self._receipt(self.lot_001, 10, unit_cost=5.0)
        await self._receipt(self.lot_002, 10, unit_cost=8.0)

        await self._delivery(self.lot_002, 10)

        # LOT-001 layers should still have remaining_qty=10
        lot_001_layer = await CostLayer.filter(
            product_variant=self.variant,
            location=self.stock_location,
            lot=self.lot_001,
            quantity__gt=0,
        ).first()
        self.assertIsNotNone(lot_001_layer)
        self.assertAlmostEqual(float(lot_001_layer.remaining_qty), 10.0, places=2)

    async def test_fifo_within_lot_across_multiple_receipts(self):
        """Same lot received twice at different prices: FIFO within the lot."""
        CostLayer = get_model("CostLayer")

        # LOT-001 received in two batches at different prices
        await self._receipt(self.lot_001, 5, unit_cost=5.0)  # older batch: $5
        await self._receipt(self.lot_001, 5, unit_cost=7.0)  # newer batch: $7

        # Deliver 5 units of LOT-001 — should consume the $5 batch first (FIFO)
        delivery_move = await self._delivery(self.lot_001, 5)

        outgoing = await CostLayer.filter(
            transfer_move=delivery_move,
            quantity__lt=0,
        ).first()
        self.assertIsNotNone(outgoing)
        self.assertAlmostEqual(float(outgoing.unit_cost), 5.0, places=2)

    async def test_non_lot_product_fifo_unaffected(self):
        """Non-lot-tracked product FIFO consumption is unchanged."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        CostLayer = get_model("CostLayer")
        TransferMove = get_model("TransferMove")

        product = await Product.create(
            name="PLC No-Lot Product",
            product_type="Storable",
            tracking="None",
            category=self.category,
        )
        variant = await ProductVariant.filter(product=product).first()

        # Two receipts at different prices
        await TransferMove.record(
            product_variant=variant,
            quantity=10,
            dest_location=self.stock_location,
            move_type="Receipt",
            unit_cost=3.0,
            origin="TEST",
        )
        await TransferMove.record(
            product_variant=variant,
            quantity=10,
            dest_location=self.stock_location,
            move_type="Receipt",
            unit_cost=6.0,
            origin="TEST",
        )

        # Deliver 10 units — FIFO should consume the $3 batch first
        delivery_move = await TransferMove.record(
            product_variant=variant,
            quantity=10,
            source_location=self.stock_location,
            dest_location=self.customer_location,
            move_type="Delivery",
            origin="TEST",
        )

        outgoing = await CostLayer.filter(
            transfer_move=delivery_move,
            quantity__lt=0,
        ).first()
        self.assertIsNotNone(outgoing)
        self.assertAlmostEqual(float(outgoing.unit_cost), 3.0, places=2)


class TestAverageCostWritePath(TestCase):
    """AVCO is maintained on the product when layers are written, not summed on read."""

    async def _avg_product(self, name):
        ProductCategory = get_model("ProductCategory")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        category = await ProductCategory.create(name=f"{name} Cat", costing_method="Average")
        product = await Product.create(name=name, product_type="Storable", track_inventory=True, category=category)
        variant = await ProductVariant.filter(product=product).first()
        return product, variant

    async def _location(self, name):
        return await get_model("Location").create(name=name, location_type="Storage")

    async def test_average_cost_maintained_on_receipts(self):
        TransferMove = get_model("TransferMove")
        Product = get_model("Product")

        product, variant = await self._avg_product("AVCO Widget")
        dst = await self._location("AVCO Stock A")

        # Receipt 1: 10 @ 5.00 -> average 5.00
        await TransferMove.record(
            product_variant=variant,
            quantity=10,
            dest_location=dst,
            move_type="Receipt",
            unit_cost=5.0,
            origin="avco-r1",
        )
        product = await Product.filter(id=product.id).first()
        self.assertAlmostEqual(float(product.average_cost), 5.0, places=2)
        self.assertAlmostEqual(float(await product.get_cost()), 5.0, places=2)

        # Receipt 2: 10 @ 7.00 -> weighted average (50 + 70) / 20 = 6.00
        await TransferMove.record(
            product_variant=variant,
            quantity=10,
            dest_location=dst,
            move_type="Receipt",
            unit_cost=7.0,
            origin="avco-r2",
        )
        product = await Product.filter(id=product.id).first()
        self.assertAlmostEqual(float(product.average_cost), 6.0, places=2)
        # get_cost returns the maintained value (no read-time layer sum needed).
        self.assertAlmostEqual(float(await product.get_cost()), 6.0, places=2)

    async def test_get_cost_falls_back_to_layers_when_unmaintained(self):
        """Legacy/unmaintained products (average_cost still 0) compute from layers."""
        CostLayer = get_model("CostLayer")
        Product = get_model("Product")

        product, variant = await self._avg_product("AVCO Legacy")
        dst = await self._location("AVCO Stock B")

        # Write a layer directly (bypassing the maintenance hook) so average_cost
        # stays 0, simulating data created before the field existed.
        await CostLayer.create(
            product_variant=variant,
            location=dst,
            quantity=4,
            remaining_qty=4,
            unit_cost=9.0,
            move_type="Receipt",
        )

        product = await Product.filter(id=product.id).first()
        self.assertEqual(float(product.average_cost), 0.0)
        # Falls back to the layer computation: 36 / 4 = 9.0
        self.assertAlmostEqual(float(await product.get_cost()), 9.0, places=2)
