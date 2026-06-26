"""
Tests for Sale-Inventory bridging module.

Tests delivery creation from confirmed sale orders, qty_delivered tracking
from validated transfers, delivery status computation, and cancellation cascades.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module sale_inventory
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestDeliveryCreation(TestCase):
    """Test that confirming a sale order creates outbound transfers."""

    async def _create_storable_product(self, name="Test Product"):
        """Helper to create a storable product with a variant."""
        Product = get_model("Product")
        product = await Product.create(
            name=name,
            product_type="Storable",
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return product, variant

    async def _create_service_product(self, name="Test Service"):
        """Helper to create a service product with a variant."""
        Product = get_model("Product")
        product = await Product.create(
            name=name,
            product_type="Service",
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return product, variant

    async def _create_confirmed_order(self, lines_data):
        """Helper to create and confirm a sale order with given lines."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)

        contact = await Contact.create(name="Delivery Test Customer")
        order = await SaleOrder.create(
            contact=contact.id,
            pricelist=pricelist.id,
        )

        for line_data in lines_data:
            line_data.setdefault("description", "Test Line")
            await SaleOrderLine.create(
                order=order.id,
                display_type="Product",
                **line_data,
            )

        await order.action_confirm()
        return order

    async def test_confirm_creates_outbound_transfer(self):
        """Test that confirming an order with storable products creates a delivery transfer."""
        Transfer = get_model("Transfer")
        _, variant = await self._create_storable_product("Delivery Widget")

        if not variant:
            self.skipTest("product variant not found")

        order = await self._create_confirmed_order(
            [
                {"product_variant": variant.id, "quantity": 5, "unit_price": 10.0},
            ]
        )

        # Find the delivery transfer by origin
        transfers = await Transfer.filter(origin=order.name).all()
        self.assertGreaterEqual(len(transfers), 1)

    async def test_confirm_only_creates_delivery_for_storable_products(self):
        """Test that service products do not generate delivery transfers."""
        Transfer = get_model("Transfer")
        _, service_variant = await self._create_service_product("Consulting Service")

        if not service_variant:
            self.skipTest("service product variant not found")

        order = await self._create_confirmed_order(
            [
                {"product_variant": service_variant.id, "quantity": 1, "unit_price": 100.0},
            ]
        )

        transfers = await Transfer.filter(origin=order.name).all()
        self.assertEqual(len(transfers), 0)

    async def test_cancel_order_cancels_delivery(self):
        """Test that cancelling a sale order cancels associated transfers."""
        Transfer = get_model("Transfer")
        _, variant = await self._create_storable_product("Cancel Delivery Widget")

        if not variant:
            self.skipTest("product variant not found")

        order = await self._create_confirmed_order(
            [
                {"product_variant": variant.id, "quantity": 3, "unit_price": 15.0},
            ]
        )

        transfers_before = await Transfer.filter(origin=order.name).all()
        self.assertGreaterEqual(len(transfers_before), 1)

        await order.action_cancel()

        # All non-done transfers should be cancelled
        transfers_after = await Transfer.filter(origin=order.name, state__nin=["Cancelled"]).all()
        self.assertEqual(len(transfers_after), 0)

    async def test_delivery_status_nothing_to_deliver_for_services(self):
        """Test that an all-service order has 'Nothing to Deliver' delivery status."""
        _, service_variant = await self._create_service_product("Service Only")

        if not service_variant:
            self.skipTest("service product variant not found")

        order = await self._create_confirmed_order(
            [
                {"product_variant": service_variant.id, "quantity": 1, "unit_price": 50.0},
            ]
        )

        self.assertEqual(order.delivery_status, "Nothing to Deliver")


class TestDeliveryStatus(TestCase):
    """Test delivery_status computed field transitions."""

    async def test_delivery_status_to_deliver_after_confirm(self):
        """Test that confirmed order with storable products shows 'To Deliver'."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Product = get_model("Product")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)

        product = await Product.create(name="Status Widget", product_type="Storable")
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        contact = await Contact.create(name="Status Test Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Status Widget",
            product_variant=variant.id,
            quantity=10,
            unit_price=5.0,
        )

        await order.action_confirm()
        # Refetch to get recomputed fields
        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.delivery_status, "To Deliver")

    async def test_action_mark_done_blocked_until_fully_delivered(self):
        """Test that action_mark_done fails when delivery is pending."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Product = get_model("Product")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)

        product = await Product.create(name="Block Done Widget", product_type="Storable")
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        contact = await Contact.create(name="Block Done Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Block Done Widget",
            product_variant=variant.id,
            quantity=5,
            unit_price=10.0,
        )

        await order.action_confirm()

        with self.assertRaises(UserError):
            await order.action_mark_done()


class TestQtyDeliveredTracking(TestCase):
    """Test qty_delivered computation from transfer line done_qty."""

    async def test_qty_delivered_default_zero(self):
        """Test that qty_delivered starts at 0 for a new sale line."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Product = get_model("Product")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)

        product = await Product.create(name="Zero Delivered Widget", product_type="Storable")
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        contact = await Contact.create(name="Zero Delivered Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Zero Delivered Widget",
            product_variant=variant.id,
            quantity=10,
            unit_price=5.0,
        )

        self.assertAlmostEqual(float(line.qty_delivered or 0), 0.0, places=2)

    async def test_deliveries_count_computed(self):
        """Test that deliveries_count reflects related transfers."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Product = get_model("Product")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)

        product = await Product.create(name="Count Widget", product_type="Storable")
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        contact = await Contact.create(name="Count Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Count Widget",
            product_variant=variant.id,
            quantity=5,
            unit_price=10.0,
        )

        await order.action_confirm()

        # Recompute deliveries_count
        order = await SaleOrder.filter(id=order.id).first()
        await order.compute_deliveries_count()
        self.assertGreaterEqual(order.deliveries_count, 1)
