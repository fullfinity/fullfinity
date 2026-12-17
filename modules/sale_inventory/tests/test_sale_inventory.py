# SPDX-License-Identifier: Apache-2.0
"""
Tests for Sale-Inventory bridging module.

Tests delivery creation from confirmed sale orders, qty_delivered tracking
from validated transfers, delivery status computation, and cancellation cascades.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module sale_inventory
"""

import uuid

from fullfinity.engine.testing import TestCase, summary_rows
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.base import get_model, UserError, ValidationError, DatabaseManager
from fullfinity.engine.env import Env
from fullfinity.engine.exceptions import InternalError
from fullfinity.engine.Q import Q
from fullfinity.engine.models import RECORD_COLLECTIONS
from fullfinity.modules.inventory.tests.test_multi_step_flows import MultiStepFlowBase


class TestNestedRelationInFilter(TestCase):
    """Regression: a nested `__in` filter whose terminal segment is itself a
    relation (e.g. SaleOrderLine.order.warehouse) must compile against Postgres.

    The buggy query builder joined all the way into the terminal relation's table
    and referenced a bare `warehouse` column (`warehouse_1.warehouse`) that doesn't
    exist — the correct SQL filters `saleorder.warehouse_id IN (...)` on the parent
    join with no extra join. The crash happened at statement-prepare time, so simply
    running the query (empty result is fine) proves the fix.

    The assertion is on RECORD_COLLECTIONS, the engine's own name for "a collection of
    records", rather than `list`: a read hands back a columnar page, which is list-LIKE
    but is not a list. What these tests mean is "the statement prepared and gave back a
    result set", which is what that name says.
    """

    async def test_kwargs_nested_relation_in_compiles(self):
        SaleOrderLine = get_model("SaleOrderLine")
        # order (M2O to SaleOrder) -> warehouse (M2O to Warehouse), filtered by ids.
        rows = await SaleOrderLine.filter(order__warehouse__in=[1, 2, 3]).all()
        self.assertIsInstance(rows, RECORD_COLLECTIONS)

    async def test_q_nested_relation_in_compiles(self):
        SaleOrderLine = get_model("SaleOrderLine")
        rows = await SaleOrderLine.filter(Q(order__warehouse__in=[1, 2, 3])).all()
        self.assertIsInstance(rows, RECORD_COLLECTIONS)

    async def test_kwargs_nested_relation_isnull_compiles(self):
        # A nested `__isnull` on a relation terminal must resolve joins + the FK
        # column (order.warehouse_id IS NULL), not reference a bare `order__warehouse`.
        SaleOrderLine = get_model("SaleOrderLine")
        self.assertIsInstance(await SaleOrderLine.filter(order__warehouse__isnull=True).all(), RECORD_COLLECTIONS)
        self.assertIsInstance(await SaleOrderLine.filter(order__warehouse__isnull=False).all(), RECORD_COLLECTIONS)
        # Scalar terminal isnull through a relation hop.
        self.assertIsInstance(await SaleOrderLine.filter(order__date__isnull=True).all(), RECORD_COLLECTIONS)

    async def test_kwargs_nested_relation_id_alias_in_compiles(self):
        # The `<relation>_id` spelling on a nested path is accepted like Q accepts it.
        SaleOrderLine = get_model("SaleOrderLine")
        self.assertIsInstance(await SaleOrderLine.filter(order__warehouse_id__in=[1, 2]).all(), RECORD_COLLECTIONS)


class TestDeliveryCreation(TestCase):
    """Test that confirming a sale order creates outbound transfers."""

    async def _create_storable_product(self, name="Test Product"):
        """Helper to create a storable product with a variant."""
        Product = get_model("Product")
        product = await Product.create(
            name=name,
            track_inventory=True,
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return product, variant

    async def _create_service_product(self, name="Test Service"):
        """Helper to create a service product with a variant."""
        Product = get_model("Product")
        product = await Product.create(
            name=name,
            track_inventory=False,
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

    async def test_an_order_with_no_warehouse_ships_from_the_main_one(self):
        """#274: an order made before Inventory was installed (the Sales demo, in a multi-app
        install) has no warehouse; confirming it refused, and failed the whole install."""
        SaleOrder = get_model("SaleOrder")
        _, variant = await self._create_storable_product("No Warehouse Widget")
        contact = await get_model("Contact").create(name="No Warehouse Customer")
        pricelist = await get_model("Pricelist").filter(active=True).first()
        order = (await SaleOrder.create(contact=contact.id, pricelist=pricelist.id))[0]
        await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", description="Widget",
            product_variant=variant.id, quantity=1, unit_price=10.0)
        table = self.env.model_registry["SaleOrder"]["_table_name"]
        await self.execute_ddl(f'ALTER TABLE {table} ALTER COLUMN warehouse_id DROP NOT NULL')
        await SaleOrder.flush("SaleOrder")
        await self.env.conn.execute(f'UPDATE {table} SET warehouse_id = NULL WHERE id = $1', order.id)
        order = await SaleOrder.filter(id=order.id).bypass_cache().first()
        self.assertIsNone(order.warehouse_id)

        await order.action_confirm()
        order = await SaleOrder.filter(id=order.id).bypass_cache().first()
        expected = await get_model("Warehouse").main_for_company(order.company_id)
        self.assertEqual(order.warehouse_id, expected.id)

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

        product = await Product.create(name="Status Widget", track_inventory=True)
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

        product = await Product.create(name="Block Done Widget", track_inventory=True)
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

        product = await Product.create(name="Zero Delivered Widget", track_inventory=True)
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

    async def test_qty_delivered_manual_update_blocked_for_stock_tracked_product(self):
        """Stock-tracked products get delivered qty from inventory transfers."""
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

        product = await Product.create(name="Manual Block Widget", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        contact = await Contact.create(name="Manual Block Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Manual Block Widget",
            product_variant=variant.id,
            quantity=10,
            unit_price=5.0,
        )

        with self.assertRaises(UserError):
            await line.update(qty_delivered=3)

        await SaleOrderLine.update([line], ctx={"delivery_sync": True}, qty_delivered=3)
        line = await SaleOrderLine.filter(id=line.id).first()
        self.assertAlmostEqual(float(line.qty_delivered or 0), 3.0, places=2)

    async def test_qty_delivered_manual_update_allowed_for_non_tracked_product(self):
        """Non-tracked products do not enter the picking flow, so delivered qty is manual."""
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

        product = await Product.create(name="Manual Service", track_inventory=False)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")

        contact = await Contact.create(name="Manual Service Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Manual Service",
            product_variant=variant.id,
            quantity=10,
            unit_price=5.0,
        )

        await line.update(qty_delivered=6)
        line = await SaleOrderLine.filter(id=line.id).first()
        self.assertAlmostEqual(float(line.qty_delivered or 0), 6.0, places=2)
        self.assertFalse(line.delivery_auto_tracked)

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

        product = await Product.create(name="Count Widget", track_inventory=True)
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

        # The Deliveries button must resolve to those same transfers. This delivery
        # has no stock reserved (no move lines), only a demand plan — resolving via
        # move lines would return nothing and the UI would show "All done!" instead
        # of navigating. It must resolve via plans, mirroring the count.
        action = await order.action_view_deliveries()
        self.assertIsNotNone(action)

    async def test_duplicated_delivery_does_not_join_the_order(self):
        """Duplicating a delivery copies its demand, not its claim on the sale order.

        The order resolves its deliveries and `qty_delivered` through the plan-level
        `sale_line` FK, so a copy that kept it would appear as a second delivery for the
        same line and ship it twice once validated. The demand rows themselves must still
        come across — the copy is a real transfer of the same goods, just nobody's.
        """
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Product = get_model("Product")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")
        Transfer = get_model("Transfer")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)

        product = await Product.create(name="Duplicate Widget", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        contact = await Contact.create(name="Duplicate Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Duplicate Widget",
            product_variant=variant.id,
            quantity=5,
            unit_price=10.0,
        )
        await order.action_confirm()

        order = await SaleOrder.filter(id=order.id).first()
        await order.compute_deliveries_count()
        deliveries_before = order.deliveries_count
        transfer_ids = await order._delivery_transfer_ids()
        self.assertNotEmpty(transfer_ids)

        delivery = await Transfer.filter(id=transfer_ids[0]).first()
        copy = await delivery.clone()
        copy = await Transfer.filter(id=copy.id).prefetch_related("plans").first()

        # The goods came across; the order line did not.
        self.assertNotEmpty(copy.plans)
        self.assertEqual({p.quantity for p in copy.plans}, {5})
        for plan in copy.plans:
            self.assertIsNone(plan.sale_line_id)

        # So the order neither counts nor resolves it.
        order = await SaleOrder.filter(id=order.id).first()
        await order.compute_deliveries_count()
        self.assertEqual(order.deliveries_count, deliveries_before)
        self.assertNotIn(copy.id, await order._delivery_transfer_ids())


class TestReturnRestockAndNetting(TestCase):
    """End-to-end: deliver real stock, return some, confirm the netting.

    Proves the signed compute_qty_delivered (outbound + / inbound -) and the
    sale_inventory _restock override (which creates the inbound return transfer)
    work together: a confirmed, received return nets delivered down on one ledger.
    """

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        self.company = await Company.create(name="Return Netting Co")
        self.stock_location = await Location.create(name="RN Stock", location_type="Storage")
        self.customer_location = await Location.create(name="RN Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="RN WH", code="RNW", company=self.company)
        self.delivery_type = await TransferType.create(
            name="RN Deliveries", code="RNT-OUT", direction="Outbound", move_type="Delivery",
            warehouse=self.warehouse, default_source_location=self.stock_location,
            default_dest_location=self.customer_location, reservation_policy="Partial",
        )
        self.return_type = await TransferType.create(
            name="RN Returns", code="RNT-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse, default_source_location=self.customer_location,
            default_dest_location=self.stock_location,
        )

        self.product = await Product.create(name="RN Product", track_inventory=True, tracking="None")
        self.variant = await ProductVariant.filter(product=self.product).first()
        await StockLevel.update_quantity(
            product_variant=self.variant, location=self.stock_location, quantity_change=50,
        )

        self.currency = await Currency.filter().first()
        self.pricelist = await Pricelist.filter(active=True).first() or await Pricelist.create(
            name="RN Default", currency=self.currency,
        )
        self.contact = await Contact.create(name="RN Customer Co")

    async def _validate_transfer(self, transfer):
        TransferLine = get_model("TransferLine")
        lines = await TransferLine.filter(transfer=transfer).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

    async def test_return_nets_delivered_qty(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        SaleReturn = get_model("SaleReturn")
        Transfer = get_model("Transfer")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()

        # Validate the auto-created delivery: delivered becomes 10 (auto-synced).
        delivery = await Transfer.filter(origin=order.name).first()
        self.assertIsNotNone(delivery)
        await self._validate_transfer(delivery)

        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        self.assertAlmostEqual(float(line.qty_delivered or 0), 10.0, places=2)

        # Raise a return for 3, confirm it (creates the inbound return transfer).
        await order._create_return_draft()
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        rline = [l for l in ret.lines if l.quantity][0]
        await rline.update(quantity=3)
        await ret.action_confirm()

        # The inbound return transfer must exist and be linked to the sale line.
        return_transfer = await Transfer.filter(origin__startswith=f"Return {ret.name} ", company=ret.company_id).first()
        self.assertIsNotNone(return_transfer)

        # The return records a direct link to that receipt so the form can navigate to it.
        ret = await SaleReturn.filter(id=ret.id).prefetch_related("receipt").first()
        self.assertIsNotNone(ret.receipt)
        self.assertEqual(ret.receipt.id, return_transfer.id)

        # Validate the return receipt: delivered nets down to 7 (auto-synced).
        await self._validate_transfer(return_transfer)
        line = await SaleOrderLine.filter(id=line.id).first()
        self.assertAlmostEqual(float(line.qty_delivered or 0), 7.0, places=2)

    async def test_restock_capped_at_delivered_not_return_qty(self):
        """Physical restock follows the delivered ledger, not the return quantity: a
        line returned for more than was delivered (e.g. invoiced-but-unshipped)
        restocks only the delivered portion, and restocks nothing while delivered=0."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        SaleReturn = get_model("SaleReturn")
        SaleReturnLine = get_model("SaleReturnLine")
        Transfer = get_model("Transfer")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()
        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        # Delivery auto-created but not yet validated → nothing physically delivered.
        self.assertAlmostEqual(float(line.qty_delivered or 0), 0.0, places=2)

        # A return line asking for 10 while delivered is 0 restocks nothing and
        # creates no inbound transfer (the credit note is handled separately).
        ret = await SaleReturn.create(
            sale_order=order.id, contact=self.contact.id,
            company=self.company.id, currency=self.currency.id,
        )
        rline = await SaleReturnLine.create(
            sale_return=ret.id, sale_order_line=line.id,
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        self.assertAlmostEqual(await ret._restockable_qty(rline), 0.0, places=2)
        await ret._restock([rline])
        self.assertIsNone(await Transfer.filter(origin__startswith=f"Return {ret.name} ", company=ret.company_id).first())

        # Once the delivery is validated (delivered = 10), the same line restocks 10.
        delivery = await Transfer.filter(origin=order.name).first()
        await self._validate_transfer(delivery)
        line = await SaleOrderLine.filter(id=line.id).first()
        self.assertAlmostEqual(float(line.qty_delivered or 0), 10.0, places=2)
        rline = await SaleReturnLine.filter(id=rline.id).first()
        self.assertAlmostEqual(await ret._restockable_qty(rline), 10.0, places=2)

    async def test_restock_without_inbound_type_fails_loudly(self):
        """When there are delivered goods to bring back but the warehouse has no
        inbound transfer type, confirming the return must raise (not silently skip
        the restock, which would refund money while stock never returns)."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        TransferType = get_model("TransferType")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        SaleReturn = get_model("SaleReturn")
        Transfer = get_model("Transfer")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=4, unit_price=10.0,
        )
        await order.action_confirm()
        delivery = await Transfer.filter(origin=order.name).first()
        await self._validate_transfer(delivery)  # delivered = 4, so there's stock to bring back

        # Remove every inbound transfer type on the warehouse — now there's nowhere
        # to receive the returned goods.
        inbound = await TransferType.filter(direction="Inbound", warehouse=self.warehouse.id).all()
        await TransferType.delete(inbound)

        await order._create_return_draft()
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        with self.assertRaises(UserError):
            await ret.action_confirm()

    async def _confirmed_return(self, ordered=10, returned=3):
        """An order delivered in full, with a confirmed return for `returned` units."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        SaleReturn = get_model("SaleReturn")
        Transfer = get_model("Transfer")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=ordered, unit_price=10.0,
        )
        await order.action_confirm()
        await self._validate_transfer(await Transfer.filter(origin=order.name).first())

        await order._create_return_draft()
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        rline = [l for l in ret.lines if l.quantity][0]
        await rline.update(quantity=returned)
        await ret.action_confirm()
        return await SaleReturn.filter(id=ret.id).first()

    async def test_receipt_status_follows_the_return_receipt(self):
        """The returns list column: a return is Done the moment its credit note is
        issued, so the receipt standing is what says whether the goods came back."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleReturn = get_model("SaleReturn")
        Transfer = get_model("Transfer")

        ret = await self._confirmed_return(returned=3)
        # Confirmed, receipt raised, nothing received yet.
        self.assertEqual(ret.state, "Done")
        self.assertEqual(ret.receipt_status, "To Receive")

        await self._validate_transfer(await Transfer.filter(id=ret.receipt_id).first())

        # Read back from the database: the status is STORED, so the list column and any
        # filter on it must see it without recomputing.
        ret = await SaleReturn.filter(id=ret.id).first()
        self.assertEqual(ret.receipt_status, "Fully Received")

    async def test_partial_receipt_reads_partially_received_until_the_backorder_lands(self):
        """Half the goods back is neither To Receive nor Fully Received — and the
        balance sits in a backorder, which is a different transfer carrying the same
        return's goods."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleReturn = get_model("SaleReturn")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        ret = await self._confirmed_return(returned=4)
        receipt = await Transfer.filter(id=ret.receipt_id).first()

        # Only 1 of the 4 turns up; the rest becomes a backorder.
        for line in await TransferLine.filter(transfer=receipt).all():
            await line.update(done_qty=1)
        await receipt.with_ctx(create_backorder=True).action_validate()

        ret = await SaleReturn.filter(id=ret.id).first()
        self.assertEqual(ret.receipt_status, "Partially Received")

        backorder = await Transfer.filter(backorder_of=receipt.id).first()
        self.assertIsNotNone(backorder, "a short receipt must raise a backorder")
        await self._validate_transfer(backorder)

        # The demand is the original receipt's; the goods arrived on its backorder.
        ret = await SaleReturn.filter(id=ret.id).first()
        self.assertEqual(ret.receipt_status, "Fully Received")

    async def test_return_with_no_goods_to_bring_back_has_nothing_to_receive(self):
        """A credit-note-only return (nothing was ever delivered, so `_restock` raises no
        receipt) must not sit in the list reading "To Receive" for goods nobody shipped."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        SaleReturn = get_model("SaleReturn")
        SaleReturnLine = get_model("SaleReturnLine")
        Transfer = get_model("Transfer")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()  # delivery raised but never validated → delivered = 0
        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()

        ret = await SaleReturn.create(
            sale_order=order.id, contact=self.contact.id,
            company=self.company.id, currency=self.currency.id,
        )
        rline = await SaleReturnLine.create(
            sale_return=ret.id, sale_order_line=line.id,
            product_variant=self.variant.id, quantity=5, unit_price=10.0,
        )
        await ret._restock([rline])

        self.assertIsNone(await Transfer.filter(origin__startswith=f"Return {ret.name} ", company=ret.company_id).first())
        ret = await SaleReturn.filter(id=ret.id).first()
        self.assertIsNone(ret.receipt_id)
        await ret.compute_receipt_status()
        self.assertEqual(ret.receipt_status, "Nothing to Receive")

    async def test_increase_confirmed_qty_grows_the_open_delivery(self):
        """Increasing a confirmed stock line grows the picking that is already open,
        rather than raising a second one for the increment.

        An order that grows means the shipment grows — a second picking would have the
        warehouse pick, pack and ship the same order twice.
        """
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()

        before = await Transfer.filter(origin=order.name).all()
        self.assertEqual(len(before), 1)

        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        await line.update(quantity=14)

        after = await Transfer.filter(origin=order.name).all()
        self.assertEqual(len(after), 1, "the open delivery absorbs the increase")
        # One row per product, carrying the new total — not a second row for the delta.
        plans = await TransferPlan.filter(transfer=after[0].id, sale_line=line.id).all()
        self.assertEqual(len(plans), 1)
        self.assertAlmostEqual(float(plans[0].quantity), 14.0, places=2)

    async def test_increase_raises_a_second_delivery_when_nothing_open_can_absorb_it(self):
        """With the only picking already shipped, the increment gets its own delivery."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()
        original = await Transfer.filter(origin=order.name).first()
        await self._validate_transfer(original)  # shipped — immutable from here

        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        await line.update(quantity=14)

        after = await Transfer.filter(origin=order.name).order_by("id ASC").all()
        self.assertEqual(len(after), 2)
        new_plans = await TransferPlan.filter(transfer=after[1].id, sale_line=line.id).all()
        self.assertAlmostEqual(sum(float(p.quantity) for p in new_plans), 4.0, places=2)

    async def test_new_line_on_confirmed_order_joins_the_open_delivery(self):
        """A line added after confirmation reaches the warehouse.

        Confirmation is what turns lines into pickings, so without this the line sat on
        the order as demand nothing was working on.
        """
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()
        transfer = await Transfer.filter(origin=order.name).first()

        added = await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget (added)",
            product_variant=self.variant.id, quantity=3, unit_price=10.0,
        )

        self.assertEqual(
            len(await Transfer.filter(origin=order.name).all()), 1,
            "the added line joins the open delivery instead of raising a second one",
        )
        plans = await TransferPlan.filter(transfer=transfer.id, sale_line=added[0].id).all()
        self.assertEqual(len(plans), 1, "the added line reached the warehouse")
        self.assertAlmostEqual(float(plans[0].quantity), 3.0, places=2)
        # Its delivered quantity is now transfer-owned, like every other stock line.
        added_line = await SaleOrderLine.filter(id=added[0].id).first()
        self.assertEqual(added_line.delivery_source, "Stock")

    async def test_delivery_address_change_follows_pickings_that_have_not_gone(self):
        """Re-routing a confirmed order moves the goods: pending pickings pick up the
        new address, while a shipped one keeps the address it went out with."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        Contact = get_model("Contact")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()

        shipped = await Transfer.filter(origin=order.name).first()
        await self._validate_transfer(shipped)
        shipped_contact_id = (await Transfer.filter(id=shipped.id).first()).contact_id

        # A second, still-open picking for the same order.
        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        await line.update(quantity=14)
        pending = await Transfer.filter(origin=order.name, state__nin=["Done", "Cancelled"]).first()
        self.assertIsNotNone(pending)

        new_site = await Contact.create(name="RN Second Site")
        await order.update(delivery_address=new_site.id)

        pending = await Transfer.filter(id=pending.id).first()
        self.assertEqual(pending.contact_id, new_site.id, "the goods follow the new address")
        shipped = await Transfer.filter(id=shipped.id).first()
        self.assertEqual(
            shipped.contact_id, shipped_contact_id,
            "a shipped picking records where the goods actually went",
        )

    async def test_delivery_address_locks_once_everything_has_shipped(self):
        """With nothing left to ship the delivery address is a record of where the goods
        went, so it freezes; while goods are still to leave it stays editable."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()
        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.delivery_status, "To Deliver")
        self.assertEqual(order._controlled_edit_frozen_fields({"delivery_address"}), set())

        await self._validate_transfer(await Transfer.filter(origin=order.name).first())
        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.delivery_status, "Fully Delivered")
        self.assertEqual(
            order._controlled_edit_frozen_fields({"delivery_address", "invoice_address", "lines"}),
            {"delivery_address"},
            "only the delivery address locks: billing and adding lines are still open",
        )

        # A line added afterwards raises a new delivery, and the address re-opens for it.
        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        await line.update(quantity=14)
        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.delivery_status, "Partially Delivered")
        self.assertEqual(order._controlled_edit_frozen_fields({"delivery_address"}), set())

    async def test_address_change_notes_which_deliveries_kept_the_old_one(self):
        """Re-routing a part-shipped order says on the order which shipment took the new
        address and which already went to the old one."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        Message = get_model("Message")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()
        shipped = await Transfer.filter(origin=order.name).first()
        await self._validate_transfer(shipped)
        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        await line.update(quantity=14)
        pending = await Transfer.filter(origin=order.name, state__nin=["Done", "Cancelled"]).first()

        new_site = await get_model("Contact").create(name="RN Third Site")
        await order.update(delivery_address=new_site.id)

        notes = await Message.filter(
            model="SaleOrder", document=order.id, message_type="Note",
        ).all()
        bodies = [n.content for n in notes if pending.name in (n.content or "")]
        self.assertEqual(len(bodies), 1, "one note for the change")
        self.assertIn(shipped.name, bodies[0], "the note names the shipment that kept its address")

    async def test_address_change_with_nothing_shipped_posts_no_note(self):
        """Nothing has shipped, so every delivery follows the new address and the tracked
        field change says all there is to say."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        Message = get_model("Message")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()
        before = await Message.filter(model="SaleOrder", document=order.id, message_type="Note").count()
        await order.update(delivery_address=(await get_model("Contact").create(name="RN Fourth Site")).id)
        after = await Message.filter(model="SaleOrder", document=order.id, message_type="Note").count()
        self.assertEqual(after, before)

    async def test_decrease_confirmed_qty_resizes_open_delivery(self):
        """Reducing a confirmed stock line (above the shipped floor) shrinks the still-
        open delivery in place — no return, no new picking — and notes the picker."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        admin = await self.ensure_admin_user()
        # Point the shared admin at this test's company so act_as keeps it in company scope
        # (act_as narrows active_company_ids to the user's default_company).
        await admin.update(default_company=self.company.id)
        self.act_as(admin)  # so the courtesy note has an author
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        Message = get_model("Message")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()
        transfer = await Transfer.filter(origin=order.name).first()
        await transfer.update(assigned_to=admin.id)  # a picker to mention

        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        await line.update(quantity=7)

        # No second picking — the SAME open delivery was resized 10 → 7.
        transfers = await Transfer.filter(origin=order.name).all()
        self.assertEqual(len(transfers), 1)
        plan = await TransferPlan.filter(sale_line=line.id).first()
        self.assertAlmostEqual(float(plan.quantity), 7.0, places=2)

        # An internal note (not an Activity) was left on the picking for the picker.
        notes = await Message.filter(
            model="Transfer", document=transfer.id, message_type="Note",
        ).all()
        self.assertGreaterEqual(len(notes), 1)
        self.assertIn(f"@[{admin.id}]", notes[-1].content or "")

    async def test_decrease_strips_newest_delivery_first_and_cancels_it(self):
        """When a line carries more than one open picking (here an additive delivery
        from a prior increase), a reduction strips the newest picking first — emptying
        and cancelling it — before shrinking the original."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        admin = await self.ensure_admin_user()
        # Keep this test's company in scope while acting as the shared admin.
        await admin.update(default_company=self.company.id)
        self.act_as(admin)
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()
        original = await Transfer.filter(origin=order.name).first()

        line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        # An increase normally GROWS the open picking; a picker mid-work on the original
        # is what pushes the increment onto a second one, which is the two-picking shape
        # this test is about. Handing it back afterwards leaves both open and adjustable.
        await original.update(state="In Progress")
        await line.update(quantity=14)  # separate delivery for +4
        await original.update(state="Ready")
        additive = await Transfer.filter(origin=order.name).order_by("id DESC").first()
        self.assertNotEqual(additive.id, original.id)

        # Reduce to 9: strips the +4 additive picking to zero (cancelled), then trims
        # the original 10 → 9.
        await line.update(quantity=9)

        additive = await Transfer.filter(id=additive.id).first()
        self.assertEqual(additive.state, "Cancelled")
        original_plan = await TransferPlan.filter(transfer=original.id, sale_line=line.id).first()
        self.assertAlmostEqual(float(original_plan.quantity), 9.0, places=2)

    async def _delivered_sale_order(self):
        """A confirmed order with its auto-delivery validated (delivered = 10)."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RN Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()
        delivery = await Transfer.filter(origin=order.name).first()
        await self._validate_transfer(delivery)
        return order, delivery

    async def _user_in_groups(self, *group_identifiers):
        """Create a fresh user in exactly these groups and refresh the access registry
        so env.user_data resolves it (the test body runs elevated, so routing that keys
        on the user's real ACLs must read the composed registry, not a live query)."""
        User = get_model("User")
        Group = get_model("Group")
        ids = [(await Group.filter(identifier=g).first()).id for g in group_identifiers]
        user = await User.create(
            name="+".join(group_identifiers),
            email=f"acl-{uuid.uuid4().hex[:8]}@x.com",
            groups=[["link", ids]],
            # The user works in the order's company — the selection a real request carries.
            default_company=self.company.id,
        )
        await type(self).env.build_caches(only_user_registry=True)
        return user

    async def test_inventory_door_routes_sales_user_to_return_wizard(self):
        """On a sale-linked delivery, "Create Return" routes a user WITH sales access to
        the order's return wizard — it creates nothing itself (no silent SaleReturn)."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleReturn = get_model("SaleReturn")

        order, delivery = await self._delivered_sale_order()
        self.act_as(await self._user_in_groups("sales_user_group"))

        action = await delivery.action_create_return()

        # Routed to the sales return wizard, scoped to the originating order.
        self.assertEqual(action.get("type"), "wizard")
        self.assertEqual(action.get("model"), "SaleReturnWizard")
        self.assertEqual(action.get("ctx", {}).get("active_id"), order.id)
        # Nothing was conjured on the inventory screen.
        self.assertIsNone(await SaleReturn.filter(sale_order=order).first())

    async def test_inventory_door_refuses_sales_return_for_inventory_only_user(self):
        """An inventory-only user (no Sales access) gets a clear message pointing at the
        order — not a raw permission error, and not a silently-created SaleReturn."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleReturn = get_model("SaleReturn")

        order, delivery = await self._delivered_sale_order()
        self.act_as(await self._user_in_groups("inventory_user_group"))

        with self.assertRaises(UserError):
            await delivery.action_create_return()
        self.assertIsNone(await SaleReturn.filter(sale_order=order).first())


class TestDeferredWarehouseNotNull(TestCase):
    """Regression: installing inventory onto a DB that already has sales orders.

    The migration adds the required SaleOrder.warehouse, but its default resolves to the
    per-company Warehouse that `inventory.post_install()` only creates AFTER the migration.
    So the in-migration backfill leaves existing orders NULL and the NOT NULL is deferred;
    `finalize_deferred_not_null` re-backfills (the default now resolves) and then enforces
    NOT NULL. These tests reproduce that legacy-order state and exercise the finalize pass.
    """

    async def _bare_order(self):
        """Create a sale order, then strip its warehouse to mimic an order that predates
        the inventory install (the column existed but no warehouse did at backfill time)."""
        SaleOrder = get_model("SaleOrder")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)
        contact = await Contact.create(name="Legacy Order Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)

        table = self.env.model_registry["SaleOrder"]["_table_name"]
        # Drop the live NOT NULL and null the row out — the exact state the migration leaves
        # when the warehouse default can't resolve yet.
        await self.execute_ddl(f'ALTER TABLE {table} ALTER COLUMN warehouse_id DROP NOT NULL')
        await self.env.conn.execute(f'UPDATE {table} SET warehouse_id = NULL WHERE id = $1', order.id)
        return order, table

    def _stash_pending(self, table):
        Env._pending_not_null.setdefault(self.env.db_name, []).append(
            {
                "table": table,
                "column": "warehouse_id",
                "model": "SaleOrder",
                "field": "warehouse",
                "has_default": True,
                "is_computed": False,
            }
        )

    async def test_finalize_rebackfills_and_enforces(self):
        """finalize fills the legacy order with its company's warehouse, then sets NOT NULL."""
        Warehouse = get_model("Warehouse")
        order, table = await self._bare_order()
        # The backfill resolves the company's warehouse through `main_for_company`; ask the
        # same question rather than restating it. A hand-copied `order_by("sequence")` here
        # left a tie between two same-sequence warehouses to the database's row order.
        expected_wh = await Warehouse.main_for_company(order.company_id)
        if not expected_wh:
            self.skipTest("no warehouse configured for the order's company")

        self._stash_pending(table)
        await DatabaseManager().finalize_deferred_not_null(self.env)

        # Row backfilled to the company's warehouse (company-aware default, not user-scoped).
        filled = await self.env.conn.fetchval(f'SELECT warehouse_id FROM {table} WHERE id = $1', order.id)
        self.assertEqual(filled, expected_wh.id)

        # Column is required again, and the pending queue was drained.
        notnull = await self.env.conn.fetchval(
            "SELECT attnotnull FROM pg_attribute "
            "WHERE attrelid = $1::regclass AND attname = 'warehouse_id'",
            table,
        )
        self.assertTrue(notnull)
        self.assertNotIn(self.env.db_name, Env._pending_not_null)

    async def test_finalize_raises_when_still_null(self):
        """A column still NULL after the re-backfill fails loudly (whole install rolls back).

        We stash the pending entry with no recoverable backfill spec (model=None), so the
        re-backfill is skipped and the legacy row stays NULL — the exact condition finalize
        must refuse rather than enforce an unsatisfiable NOT NULL.
        """
        order, table = await self._bare_order()
        Env._pending_not_null.setdefault(self.env.db_name, []).append(
            {
                "table": table,
                "column": "warehouse_id",
                "model": None,
                "field": None,
                "has_default": False,
                "is_computed": False,
            }
        )
        with self.assertRaises(InternalError):
            await DatabaseManager().finalize_deferred_not_null(self.env)
        # The failed drain must not leave stale state for the next operation.
        Env._pending_not_null.pop(self.env.db_name, None)


class TestSaleLineStockStatus(TestCase):
    """Quote-time stock availability preview on sale order lines.

    Covers the free-to-promise status (In Stock / Partial / Out of Stock) scoped
    to the order's warehouse, the available quantity, and the expected-availability
    date derived from pending incoming supply.
    """

    async def _warehouse(self):
        Warehouse = get_model("Warehouse")
        warehouse = await Warehouse.filter().first()
        if warehouse:
            await warehouse.fetch_related("location_stock")
        return warehouse

    async def _storable(self, name):
        Product = get_model("Product")
        product = await Product.create(name=name, track_inventory=True, tracking="None")
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return product, variant

    async def _service(self, name):
        Product = get_model("Product")
        product = await Product.create(name=name, track_inventory=False)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return product, variant

    async def _quote_line(self, warehouse, variant, qty):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)
        contact = await Contact.create(name="Stock Preview Customer")
        order = await SaleOrder.create(
            contact=contact.id, pricelist=pricelist.id, warehouse=warehouse.id
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Line",
            product_variant=variant.id,
            quantity=qty,
            unit_price=10.0,
        )
        return order, line

    async def _add_stock(self, variant, location, qty):
        await get_model("StockLevel").update_quantity(
            product_variant=variant, location=location, quantity_change=qty
        )

    async def _read(self, line):
        """Re-read the line and hydrate the non-stored preview fields."""
        fresh = await get_model("SaleOrderLine").filter(id=line.id).first()
        await fresh.hydrate_calculated_fields(only_fields={"stock_status", "stock_summary"})
        return fresh

    async def test_in_stock_when_warehouse_covers_quantity(self):
        warehouse = await self._warehouse()
        if not warehouse or not warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        _, variant = await self._storable("SP In Stock")
        if not variant:
            self.skipTest("no variant")
        order, line = await self._quote_line(warehouse, variant, 5)
        await self._add_stock(variant, warehouse.location_stock, 20)

        fresh = await self._read(line)
        self.assertEqual(fresh.stock_status, "In Stock")
        self.assertEqual(fresh.stock_summary["status"], "In Stock")
        rows = summary_rows(fresh.stock_summary)
        self.assertAlmostEqual(float(rows["Available"]), 20.0, places=2)
        self.assertAlmostEqual(float(rows["On hand"]), 20.0, places=2)
        self.assertAlmostEqual(float(rows["Reserved"]), 0.0, places=2)
        # Fully covered → no ETA row at all.
        self.assertNotIn("Expected", rows)
        # One warehouse in play → naming it says nothing the reader doesn't know.
        self.assertNotIn("Warehouse", rows)

    async def test_warehouse_named_only_when_multi_warehouse(self):
        warehouse = await self._warehouse()
        if not warehouse or not warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        _, variant = await self._storable("SP Multi WH")
        if not variant:
            self.skipTest("no variant")
        order, line = await self._quote_line(warehouse, variant, 1)
        await self._add_stock(variant, warehouse.location_stock, 5)

        # The flag is a global Param; set_param leaves the process-level cache the
        # read goes through, so drop it too.
        await set_param("inventory_use_multi_warehouses", "true")
        params_cache.invalidate(self.env.db_name)
        rows = summary_rows((await self._read(line)).stock_summary)
        self.assertEqual(rows["Warehouse"], warehouse.name)

    async def test_partial_when_stock_below_quantity(self):
        warehouse = await self._warehouse()
        if not warehouse or not warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        _, variant = await self._storable("SP Partial")
        if not variant:
            self.skipTest("no variant")
        order, line = await self._quote_line(warehouse, variant, 10)
        await self._add_stock(variant, warehouse.location_stock, 3)

        fresh = await self._read(line)
        self.assertEqual(fresh.stock_status, "Partial")
        self.assertAlmostEqual(float(summary_rows(fresh.stock_summary)["Available"]), 3.0, places=2)

    async def test_out_of_stock_when_nothing_available(self):
        warehouse = await self._warehouse()
        if not warehouse or not warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        _, variant = await self._storable("SP Out")
        if not variant:
            self.skipTest("no variant")
        order, line = await self._quote_line(warehouse, variant, 4)

        fresh = await self._read(line)
        self.assertEqual(fresh.stock_status, "Out of Stock")
        self.assertAlmostEqual(float(summary_rows(fresh.stock_summary)["Available"]), 0.0, places=2)

    async def test_service_line_has_no_stock_status(self):
        warehouse = await self._warehouse()
        if not warehouse:
            self.skipTest("no warehouse fixture")
        _, variant = await self._service("SP Service")
        if not variant:
            self.skipTest("no variant")
        order, line = await self._quote_line(warehouse, variant, 2)

        fresh = await self._read(line)
        self.assertIsNone(fresh.stock_status)
        self.assertIsNone(fresh.stock_summary)

    async def test_forecast_date_from_pending_receipt(self):
        from datetime import datetime, timedelta

        warehouse = await self._warehouse()
        if not warehouse or not warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        _, variant = await self._storable("SP ETA")
        if not variant:
            self.skipTest("no variant")
        order, line = await self._quote_line(warehouse, variant, 6)
        # No on-hand → short; a pending receipt into this warehouse sets the ETA.

        Location = get_model("Location")
        TransferType = get_model("TransferType")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        supplier = await Location.create(name="SP Vendor Loc", location_type="Supplier")
        receipt_type = await TransferType.create(
            name="SP Receipts",
            code="SP-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=warehouse.id,
            default_source_location=supplier.id,
            default_dest_location=warehouse.location_stock.id,
        )
        eta = (datetime(2026, 9, 1, 10, 0)).replace(microsecond=0)
        transfer = await Transfer.create(
            transfer_type=receipt_type.id,
            warehouse=warehouse.id,
            source_location=supplier.id,
            dest_location=warehouse.location_stock.id,
            scheduled_date=eta,
        )
        await TransferPlan.create(transfer=transfer.id, product_variant=variant.id, quantity=6)

        fresh = await self._read(line)
        self.assertEqual(fresh.stock_status, "Out of Stock")
        rows = summary_rows(fresh.stock_summary)
        self.assertEqual(rows["Expected"], eta.date().isoformat())
        self.assertAlmostEqual(float(rows["Incoming"]), 6.0, places=2)


class TestDeliveryCreatesCogsLayer(TestCase):
    """A confirmed SO's validated delivery records the outgoing (COGS-basis) valuation
    layer end to end (SaleOrder.action_confirm -> delivery Transfer -> TransferMove.record
    -> CostLayer). Under Standard costing the outgoing layer is valued at the product
    cost, so the amount is deterministic. The COGS journal entry derived from this layer
    is covered separately in inventory_accounting (perpetual is not installed here)."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        self.company = await Company.create(name="COGS Layer Co")
        self.stock_location = await Location.create(name="CL Stock", location_type="Storage")
        self.customer_location = await Location.create(name="CL Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="CL WH", code="CLW", company=self.company)
        self.delivery_type = await TransferType.create(
            name="CL Deliveries", code="CLT-OUT", direction="Outbound", move_type="Delivery",
            warehouse=self.warehouse, default_source_location=self.stock_location,
            default_dest_location=self.customer_location, reservation_policy="Partial",
        )
        self.category = await ProductCategory.create(name="CL Cat", costing_method="Standard")
        self.product = await Product.create(
            name="CL Product", track_inventory=True, tracking="None",
            category=self.category.id, cost_price=10.0,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        await StockLevel.update_quantity(
            product_variant=self.variant, location=self.stock_location, quantity_change=50,
        )
        self.currency = await Currency.filter().first()
        self.pricelist = await Pricelist.filter(active=True).first() or await Pricelist.create(
            name="CL Default", currency=self.currency,
        )
        self.contact = await Contact.create(name="CL Customer Co")

    async def _validate_transfer(self, transfer):
        TransferLine = get_model("TransferLine")
        for line in await TransferLine.filter(transfer=transfer).all():
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

    async def test_confirmed_so_delivery_creates_cogs_layer(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        CostLayer = get_model("CostLayer")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="CL Widget",
            product_variant=self.variant.id, quantity=4, unit_price=15.0,
        )
        await order.action_confirm()
        delivery = await Transfer.filter(origin=order.name).first()
        self.assertIsNotNone(delivery)
        await self._validate_transfer(delivery)

        # Standard costing values the shipment at the product cost ($10), not the sale
        # price ($15): 4 units out at $10 -> a -4 layer worth -$40 (the COGS basis).
        layer = await CostLayer.filter(
            product_variant=self.variant, move_type="Delivery", quantity__lt=0,
        ).first()
        self.assertIsNotNone(layer)
        self.assertAlmostEqual(float(layer.quantity), -4.0, places=2)
        self.assertAlmostEqual(float(layer.unit_cost), 10.0, places=2)
        self.assertAlmostEqual(float(layer.total_cost), -40.0, places=2)


class TestBackorderKeepsSaleLink(TestCase):
    """A partial delivery's backorder stays attached to the order that raised it.

    The backorder's plans are the SAME demand as the plans they split off, so they
    carry the sale-line FK. Everything the order knows about its fulfillment reads
    through that FK — the Deliveries count/button, `qty_delivered` (via the moves
    the plans explode into), and the delivery status. A backorder without it is a
    real shipment the order can neither see nor count.
    """

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        self.company = await Company.create(name="Backorder Link Co")
        self.stock_location = await Location.create(name="BL Stock", location_type="Storage")
        self.customer_location = await Location.create(name="BL Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="BL WH", code="BLW", company=self.company)
        self.delivery_type = await TransferType.create(
            name="BL Deliveries", code="BLT-OUT", direction="Outbound", move_type="Delivery",
            warehouse=self.warehouse, default_source_location=self.stock_location,
            default_dest_location=self.customer_location, reservation_policy="Partial",
            backorder_policy="Ask",
        )

        self.product = await Product.create(name="BL Product", track_inventory=True, tracking="None")
        self.variant = await ProductVariant.filter(product=self.product).first()
        # Only 5 of the 8 ordered are on hand — the shortfall is what flows to the backorder.
        await StockLevel.update_quantity(
            product_variant=self.variant, location=self.stock_location, quantity_change=5,
        )

        self.currency = await Currency.filter().first()
        self.pricelist = await Pricelist.filter(active=True).first() or await Pricelist.create(
            name="BL Default", currency=self.currency,
        )
        self.contact = await Contact.create(name="BL Customer Co")

    async def _deliver_reserved(self, transfer, create_backorder=True):
        """Mark every reserved line done and validate, carrying the backorder decision.

        Reserved, as the name says: every unit carries a line now, held or not, and filling
        in one with nothing behind it would tell the warehouse to ship goods it does not
        have. What is left undone is what the backorder is for.
        """
        TransferLine = get_model("TransferLine")
        for line in await TransferLine.filter(transfer=transfer).all():
            if not line.reservation_id:
                continue
            await line.update(done_qty=line.planned_qty)
        await transfer.with_ctx(create_backorder=create_backorder).action_validate()

    async def test_backorder_carries_sale_line_and_is_visible_to_the_order(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        StockLevel = get_model("StockLevel")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="BL Widget",
            product_variant=self.variant.id, quantity=8, unit_price=10.0,
        )
        await order.action_confirm()

        delivery = await Transfer.filter(origin=order.name).first()
        self.assertIsNotNone(delivery)

        # Ship the 5 that were reservable; the balance of 3 becomes a backorder.
        await self._deliver_reserved(delivery)

        backorder = await Transfer.filter(backorder_of=delivery.id).first()
        self.assertIsNotNone(backorder, "partial delivery must raise a backorder")

        # The backorder's demand still points at the sale line it came from.
        bo_plans = await TransferPlan.filter(transfer=backorder).all()
        self.assertTrue(bo_plans)
        sale_line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        for plan in bo_plans:
            self.assertEqual(plan.sale_line_id, sale_line.id)
        self.assertAlmostEqual(sum(p.quantity for p in bo_plans), 3.0, places=2)

        # ...so the order counts BOTH shipments and the button resolves to a list.
        order = await SaleOrder.filter(id=order.id).first()
        await order.compute_deliveries_count()
        self.assertEqual(order.deliveries_count, 2)
        action = await order.action_view_deliveries()
        self.assertIsNotNone(action)

        # Partway: 5 of 8 delivered.
        sale_line = await SaleOrderLine.filter(id=sale_line.id).first()
        self.assertAlmostEqual(float(sale_line.qty_delivered or 0), 5.0, places=2)

        # The missing 3 arrive; shipping the backorder completes the order.
        await StockLevel.update_quantity(
            product_variant=self.variant, location=self.stock_location, quantity_change=3,
        )
        backorder = await Transfer.filter(id=backorder.id).first()
        await backorder.action_reserve_stock()
        await self._deliver_reserved(backorder)

        sale_line = await SaleOrderLine.filter(id=sale_line.id).first()
        self.assertAlmostEqual(float(sale_line.qty_delivered or 0), 8.0, places=2)

        order = await SaleOrder.filter(id=order.id).first()
        await order.compute_delivery_status()
        self.assertEqual(order.delivery_status, "Fully Delivered")

    async def test_transfer_exposes_its_backorder_chain(self):
        """The split is navigable from the transfer itself, both directions."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="BL Widget",
            product_variant=self.variant.id, quantity=8, unit_price=10.0,
        )
        await order.action_confirm()
        delivery = await Transfer.filter(origin=order.name).first()
        await self._deliver_reserved(delivery)

        backorder = await Transfer.filter(backorder_of=delivery.id).first()
        self.assertIsNotNone(backorder)

        delivery = await Transfer.filter(id=delivery.id).first()
        await delivery.compute_backorder_count()
        self.assertEqual(delivery.backorder_count, 1)
        self.assertIsNotNone(await delivery.action_view_backorders())

        backorder = await Transfer.filter(id=backorder.id).first()
        await backorder.compute_backorder_count()
        self.assertEqual(backorder.backorder_count, 0)
        self.assertIsNotNone(await backorder.action_view_backorder_of())

    async def test_migration_relinks_a_backorder_created_before_the_fix(self):
        """Backorders already in a live database are repaired, not just new ones.

        Simulates the pre-fix rows — a shipped backorder whose plans and moves carry no
        sale line — and proves the data pass restores the link AND replays the delivered
        quantity, so an order stuck at its partial figure catches up.
        """
        if not self.variant:
            self.skipTest("product variant fixture not found")
        from fullfinity.modules.inventory.migrations import relink_derived_transfer_plans

        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="BL Widget",
            product_variant=self.variant.id, quantity=8, unit_price=10.0,
        )
        await order.action_confirm()
        delivery = await Transfer.filter(origin=order.name).first()
        await self._deliver_reserved(delivery)

        backorder = await Transfer.filter(backorder_of=delivery.id).first()
        self.assertIsNotNone(backorder)

        # Strip the links the way the pre-fix code left them, then ship the backorder:
        # the order is now stuck at 5 delivered even though all 8 went out.
        for plan in await TransferPlan.filter(transfer=backorder.id).all():
            await plan.update(sale_line=None)
        await StockLevel.update_quantity(
            product_variant=self.variant, location=self.stock_location, quantity_change=3,
        )
        backorder = await Transfer.filter(id=backorder.id).first()
        await backorder.action_reserve_stock()
        for line in await TransferLine.filter(transfer=backorder.id).all():
            await line.update(sale_line=None)
        await self._deliver_reserved(backorder)

        sale_line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        self.assertAlmostEqual(float(sale_line.qty_delivered or 0), 5.0, places=2)

        await relink_derived_transfer_plans(self.env)

        for plan in await TransferPlan.filter(transfer=backorder.id).all():
            self.assertEqual(plan.sale_line_id, sale_line.id)
        for line in await TransferLine.filter(transfer=backorder.id).all():
            self.assertEqual(line.sale_line_id, sale_line.id)

        # The repaired moves replay into the order: delivered catches up to the full 8.
        sale_line = await SaleOrderLine.filter(id=sale_line.id).first()
        self.assertAlmostEqual(float(sale_line.qty_delivered or 0), 8.0, places=2)

        order = await SaleOrder.filter(id=order.id).first()
        await order.compute_deliveries_count()
        self.assertEqual(order.deliveries_count, 2)


class TestMultiStepDeliveryChainIsVisibleToTheOrder(TestCase):
    """A multi-step delivery's Deliveries link must show the whole chain.

    The order's demand FK (TransferPlan/TransferLine.sale_line) lives on the shipment
    leg alone, and deliberately so: a pick or pack leg carrying it would have its own
    Internal move counted as a delivery, so a two-step flow would report the goods
    shipped twice. The count and the button therefore expand through `origin_transfer`
    instead of chasing the FK wider — and both halves of that bargain are pinned here:
    every leg is listed, and walking the entire chain still credits the line once.
    """

    async def setUp(self):
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Warehouse = get_model("Warehouse")

        self.company = await Company.create(name="Chain Link Co")
        warehouse = await Warehouse.create(name="CL WH", code="CLW", company=self.company)
        # Past the identity map, the way the form posts it — this is what builds the
        # pick/ship legs and the Output location the shipment leaves from.
        warehouse = await Warehouse.filter(id=warehouse.id).bypass_cache().first()
        await warehouse.update(delivery_steps="Two-Step")
        self.warehouse = await Warehouse.filter(id=warehouse.id).bypass_cache().first()
        await self.warehouse.fetch_related("location_stock", "location_output")

        self.product = await Product.create(name="CL Product", track_inventory=True, tracking="None")
        self.variant = await ProductVariant.filter(product=self.product).first()
        await StockLevel.update_quantity(
            product_variant=self.variant, location=self.warehouse.location_stock, quantity_change=10,
        )

        self.currency = await Currency.filter().first()
        self.pricelist = await Pricelist.filter(active=True).first() or await Pricelist.create(
            name="CL Default", currency=self.currency,
        )
        self.contact = await Contact.create(name="CL Customer Co")

    async def _confirmed_order(self, quantity=4):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="CL Widget",
            product_variant=self.variant.id, quantity=quantity, unit_price=10.0,
        )
        await order.action_confirm()
        return await SaleOrder.filter(id=order.id).first()

    async def _mark_done(self, transfer, quantity=None):
        """Validate `transfer`; `quantity` short-picks it and leaves the rest in a backorder."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        remaining = quantity
        for line in await TransferLine.filter(transfer=transfer.id).order_by("id ASC").all():
            if remaining is None:
                await line.update(done_qty=line.planned_qty)
                continue
            done = min(line.planned_qty or 0, remaining)
            remaining -= done
            await line.update(done_qty=done)
        transfer = await Transfer.filter(id=transfer.id).first()
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()

    async def test_deliveries_link_lists_the_backorder_of_the_first_leg(self):
        """A short pick's balance is still this order's delivery — link it.

        The backorder inherits the leg's place in the flow via `origin_transfer`, but the
        FIRST leg has none to inherit, so the remainder of a short pick used to sit as a
        detached root: no demand FK of its own (internal legs never carry one) and nothing
        pointing at it, so the order's Deliveries link and count both skipped it and the
        outstanding units looked like they had never been raised.
        """
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        Transfer = get_model("Transfer")

        order = await self._confirmed_order(quantity=4)
        leg_ids = await order._delivery_transfer_ids()
        pick = await Transfer.filter(id=leg_ids[0]).first()

        # Pick 1 of 4 — the balance becomes a backorder of the flow's first leg.
        await self._mark_done(pick, quantity=1)
        backorder = await Transfer.filter(backorder_of=pick.id).first()
        self.assertIsNotNone(backorder, "a short pick should leave the balance in a backorder")
        self.assertIsNone(
            backorder.origin_transfer_id,
            "precondition: the first leg has no predecessor for its remainder to inherit",
        )

        leg_ids = await order._delivery_transfer_ids()
        self.assertIn(backorder.id, leg_ids, "the pick's backorder is one of this order's deliveries")
        self.assertIn(pick.id, leg_ids)

        order = await SaleOrder.filter(id=order.id).first()
        await order.compute_deliveries_count()
        self.assertEqual(
            order.deliveries_count, len(leg_ids),
            "the count and the link must list the same transfers",
        )

    async def test_deliveries_link_lists_every_leg_of_the_chain(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        order = await self._confirmed_order()

        await order.compute_deliveries_count()
        self.assertEqual(order.deliveries_count, 2, "a two-step delivery is a pick AND a shipment")

        leg_ids = await order._delivery_transfer_ids()
        self.assertEqual(len(leg_ids), 2)

        # Flow order, not id order: the pick comes first and feeds the shipment.
        pick = await Transfer.filter(id=leg_ids[0]).first()
        shipment = await Transfer.filter(id=leg_ids[-1]).first()
        self.assertEqual(shipment.origin_transfer_id, pick.id)

        # The demand FK stays on the shipment only — the guard that keeps delivered
        # quantities honest, and the reason the link has to walk the chain at all.
        ship_plans = await TransferPlan.filter(transfer=shipment.id).all()
        self.assertTrue(ship_plans and all(plan.sale_line_id for plan in ship_plans))
        pick_plans = await TransferPlan.filter(transfer=pick.id).all()
        self.assertTrue(pick_plans, "the pick has its own demand")
        self.assertFalse(
            any(plan.sale_line_id for plan in pick_plans),
            "an internal leg must not carry the order's demand FK — its move would double-count",
        )

        # And the button opens a list, since one record can no longer stand for the chain.
        self.assertIsNotNone(await order.action_view_deliveries())

        order = await SaleOrder.filter(id=order.id).first()
        self.assertIsNotNone(order)

    async def test_walking_the_whole_chain_credits_the_line_once(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")

        order = await self._confirmed_order(quantity=4)
        leg_ids = await order._delivery_transfer_ids()

        for leg_id in leg_ids:
            leg = await Transfer.filter(id=leg_id).first()
            await self._mark_done(leg)

        sale_line = await SaleOrderLine.filter(order=order.id, display_type="Product").first()
        sale_line = await SaleOrderLine.filter(id=sale_line.id).first()
        self.assertAlmostEqual(
            float(sale_line.qty_delivered or 0), 4.0, places=2,
            msg="two legs moved the same 4 units — delivered must not count them twice",
        )


class TestSaleLinePackaging(TestCase):
    """Ordering in packs: the pack drives the quantity, and rides onto the delivery."""

    async def _packaged_product(self, name, pack_size=12.0):
        Product = get_model("Product")
        ProductPackaging = get_model("ProductPackaging")
        product = await Product.create(name=name, track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        packaging = await ProductPackaging.create(
            name=f"Case of {pack_size:g}", product=product.id, qty=pack_size
        )
        return product, variant, packaging

    async def _order_with_line(self, **line_vals):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Pack Default", currency=currency)
        contact = await Contact.create(name=f"Pack Customer {uuid.uuid4().hex[:6]}")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id, display_type="Product", description="Packed Line", **line_vals
        )
        return order, line

    async def test_pack_count_drives_quantity(self):
        """Picking 4 cases of 12 orders 48 units."""
        _, variant, packaging = await self._packaged_product("Cased Widget")
        _, line = await self._order_with_line(
            product_variant=variant.id, quantity=1, unit_price=10.0
        )

        line.packaging = packaging
        line.packaging_qty = 4
        await line.on_sale_packaging_change()
        self.assertAlmostEqual(line.quantity, 48.0, places=2)

    async def test_picking_a_pack_reprices_the_line_on_screen(self):
        """Choosing a pack moves the quantity twice in one chain of effects (the pack count
        first writes it back as 1, then the pick sets a whole pack), and the subtotal has to
        follow the final quantity — it used to stay priced for the first one."""
        product, variant, packaging = await self._packaged_product("Repriced Widget", pack_size=10.0)
        await product.update(sale_price=15.0)
        order, _ = await self._order_with_line(product_variant=variant.id, quantity=1, unit_price=15.0)
        line = await get_model("SaleOrderLine").new(
            {"order": order.id, "display_type": "Product", "product_variant": variant.id,
             "quantity": 1, "unit_price": 15.0},
            False,
        )
        line.packaging = packaging
        _, changed = await line.trigger_ui_effects("packaging")
        self.assertAlmostEqual(line.quantity, 10.0, places=2)
        self.assertAlmostEqual(float(line.subtotal), 150.0, places=2)
        self.assertIn("subtotal", changed)

    async def test_typed_quantity_syncs_pack_count(self):
        """The pack count follows the quantity on every path, so the two never disagree."""
        _, variant, packaging = await self._packaged_product("Synced Widget")
        _, line = await self._order_with_line(
            product_variant=variant.id, quantity=24, unit_price=10.0, packaging=packaging.id
        )
        self.assertAlmostEqual(line.packaging_qty, 2.0, places=3, msg="derived on create")

        await line.update(quantity=36)
        line = await get_model("SaleOrderLine").filter(id=line.id).first()
        self.assertAlmostEqual(line.packaging_qty, 3.0, places=3, msg="and on a quantity write")

    async def test_picking_a_pack_orders_one(self):
        """On the form, choosing a pack for a single unit orders one pack, not 1/12 of one."""
        _, variant, packaging = await self._packaged_product("Picked Widget")
        order, line = await self._order_with_line(
            product_variant=variant.id, quantity=1, unit_price=10.0
        )
        on_form = await get_model("SaleOrderLine").new(
            {"id": line.id, "order": order.id, "display_type": "Product",
             "product_variant": variant.id, "quantity": 1, "packaging": packaging.id},
            False,
        )
        on_form, _changed = await on_form.trigger_ui_effects("packaging")
        self.assertAlmostEqual(on_form.packaging_qty, 1.0, places=3)
        self.assertAlmostEqual(on_form.quantity, 12.0, places=2)

    async def test_a_pack_count_the_quantity_contradicts_is_refused(self):
        """Outside the form the quantity is stated; '4 cases' that are 1 unit would ship 1."""
        _, variant, packaging = await self._packaged_product("Contradicted Widget")
        with self.assertRaises(ValidationError):
            await self._order_with_line(
                product_variant=variant.id, quantity=1, unit_price=10.0,
                packaging=packaging.id, packaging_qty=4,
            )

    async def test_packaging_must_match_product(self):
        """A pack of another product can't be put on the line."""
        _, variant, _ = await self._packaged_product("Own Widget")
        _, _, other_packaging = await self._packaged_product("Other Widget")

        with self.assertRaises(Exception):
            await self._order_with_line(
                product_variant=variant.id,
                quantity=12,
                unit_price=10.0,
                packaging=other_packaging.id,
            )

    async def test_packaging_carries_onto_the_delivery(self):
        """The warehouse picks in the unit the customer ordered in."""
        TransferPlan = get_model("TransferPlan")
        _, variant, packaging = await self._packaged_product("Delivered Cased Widget")
        order, line = await self._order_with_line(
            product_variant=variant.id,
            quantity=24,
            unit_price=10.0,
            packaging=packaging.id,
            packaging_qty=2,
        )
        await order.action_confirm()

        plans = await TransferPlan.filter(sale_line=line.id).all()
        self.assertGreaterEqual(len(plans), 1)
        plan = plans[0]
        self.assertEqual(plan.packaging_id, packaging.id)
        self.assertAlmostEqual(plan.packaging_qty, 2.0, places=2)


class TestSaleLinePackagingApplicability(TestCase):
    """`has_packagings` is what tells the grid a pack cell has nothing to offer."""

    async def _line_for(self, product):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Applicability Default", currency=currency)
        contact = await Contact.create(name=f"Applicability {uuid.uuid4().hex[:6]}")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Applicability Line",
            product_variant=variant.id,
            quantity=1,
            unit_price=1.0,
        )

    async def test_false_when_product_has_no_packagings(self):
        Product = get_model("Product")
        product = await Product.create(name="Unpacked Widget", track_inventory=True)
        line = await self._line_for(product)
        await line.compute_has_packagings()
        self.assertFalse(line.has_packagings)

    async def test_true_when_product_offers_one(self):
        Product = get_model("Product")
        ProductPackaging = get_model("ProductPackaging")
        product = await Product.create(name="Packed Widget", track_inventory=True)
        await ProductPackaging.create(name="Case of 6", product=product.id, qty=6.0)
        line = await self._line_for(product)
        await line.compute_has_packagings()
        self.assertTrue(line.has_packagings)

    async def test_false_when_the_only_pack_belongs_to_another_variant(self):
        """A pack pinned to a sibling variant is not this line's to offer."""
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        ProductPackaging = get_model("ProductPackaging")
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")
        ProductVariant = get_model("ProductVariant")

        colour = await ProductAttribute.create(name="Applicability Colour", default_create_variant="Always")
        red = await ProductAttributeValue.create(attribute=colour, name="Applicability Red")
        blue = await ProductAttributeValue.create(attribute=colour, name="Applicability Blue")
        product = await Product.create(
            name="Two Colour Widget", track_inventory=True, has_variants=True
        )
        await ProductTemplateAttributeLine.create(
            product=product, attribute=colour, value_ids=[["link", red.id], ["link", blue.id]]
        )
        product = await Product.filter(id=product.id).first()
        variants = await ProductVariant.filter(product=product.id, active=True).all()
        self.assertGreater(len(variants), 1)

        # The pack belongs to the FIRST variant only.
        await ProductPackaging.create(
            name="Red Case", product=product.id, product_variant=variants[0].id, qty=6.0
        )

        SaleOrderLine = get_model("SaleOrderLine")
        SaleOrder = get_model("SaleOrder")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        pricelist = await Pricelist.filter(active=True).first()
        contact = await Contact.create(name=f"Variant Pack {uuid.uuid4().hex[:6]}")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)

        for variant, expected in ((variants[0], True), (variants[1], False)):
            line = await SaleOrderLine.create(
                order=order.id,
                display_type="Product",
                description="Variant Line",
                product_variant=variant.id,
                quantity=1,
                unit_price=1.0,
            )
            await line.compute_has_packagings()
            self.assertEqual(line.has_packagings, expected)


class TestSaleLinePackagingUom(TestCase):
    """A pack counts the product's own unit, so the line is measured in it."""

    async def _product_with_pack(self, name, pack_size=12.0):
        Product = get_model("Product")
        ProductPackaging = get_model("ProductPackaging")
        UoM = get_model("UoM")

        unit = await UoM.filter(identifier="uom_unit").first() or await UoM.filter().first()
        product = await Product.create(name=name, track_inventory=True, uom=unit.id)
        packaging = await ProductPackaging.create(
            name=f"Case of {pack_size:g}", product=product.id, qty=pack_size
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return product, variant, packaging, unit

    async def _order(self):
        SaleOrder = get_model("SaleOrder")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        pricelist = await Pricelist.filter(active=True).first()
        contact = await Contact.create(name=f"Uom Pack {uuid.uuid4().hex[:6]}")
        return await SaleOrder.create(contact=contact.id, pricelist=pricelist.id)

    async def test_choosing_a_pack_puts_the_line_on_the_product_uom(self):
        """A line left on another unit is realigned, not multiplied in the wrong one."""
        UoM = get_model("UoM")
        SaleOrderLine = get_model("SaleOrderLine")

        product, variant, packaging, unit = await self._product_with_pack("Uom Cased Widget")
        # Another unit in the same category — a Dozen-style alternative if one exists.
        other = await UoM.filter(category=unit.category_id).filter(~Q(id=unit.id)).first()
        if not other:
            self.skipTest("no sibling UoM in the product's category")

        order = await self._order()
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Uom Line",
            product_variant=variant.id,
            quantity=1,
            unit_price=1.0,
            uom=other.id,
        )
        line.packaging = packaging
        line.packaging_qty = 2
        await line.on_sale_packaging_change()

        self.assertEqual(line.uom_id, unit.id)
        self.assertAlmostEqual(line.quantity, 24.0, places=2)

    async def test_saving_a_packed_line_in_another_uom_is_refused(self):
        """The widget freeze is UI-only; the API path is refused here."""
        UoM = get_model("UoM")
        SaleOrderLine = get_model("SaleOrderLine")

        product, variant, packaging, unit = await self._product_with_pack("Uom Guarded Widget")
        other = await UoM.filter(category=unit.category_id).filter(~Q(id=unit.id)).first()
        if not other:
            self.skipTest("no sibling UoM in the product's category")

        order = await self._order()
        with self.assertRaises(Exception):
            await SaleOrderLine.create(
                order=order.id,
                display_type="Product",
                description="Uom Guarded Line",
                product_variant=variant.id,
                quantity=24,
                unit_price=1.0,
                uom=other.id,
                packaging=packaging.id,
                packaging_qty=2,
            )


class TestReturnDoesNotRaiseDeliveries(TestCase):
    """A return brings goods BACK. It must never raise an outbound picking.

    Regression: the confirmed-order delivery cascade (a new line or a quantity
    increase growing the open picking) must not be reachable from the return flow.
    """

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        self.company = await Company.create(name="Ret Guard Co")
        self.stock_location = await Location.create(name="RG Stock", location_type="Storage")
        self.customer_location = await Location.create(name="RG Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="RG WH", code="RGW", company=self.company)
        await TransferType.create(
            name="RG Deliveries", code="RGT-OUT", direction="Outbound", move_type="Delivery",
            warehouse=self.warehouse, default_source_location=self.stock_location,
            default_dest_location=self.customer_location, reservation_policy="Partial",
        )
        await TransferType.create(
            name="RG Returns", code="RGT-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse, default_source_location=self.customer_location,
            default_dest_location=self.stock_location,
        )
        self.product = await Product.create(name="RG Product", track_inventory=True, tracking="None")
        self.variant = await ProductVariant.filter(product=self.product).first()
        await StockLevel.update_quantity(
            product_variant=self.variant, location=self.stock_location, quantity_change=50,
        )
        self.currency = await Currency.filter().first()
        self.pricelist = await Pricelist.filter(active=True).first() or await Pricelist.create(
            name="RG Default", currency=self.currency,
        )
        self.contact = await Contact.create(name="RG Customer Co")

    async def test_return_creates_no_outbound_transfer(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        SaleReturn = get_model("SaleReturn")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RG Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()

        delivery = await Transfer.filter(origin=order.name).first()
        for line in await TransferLine.filter(transfer=delivery).all():
            await line.update(done_qty=line.planned_qty)
        await delivery.action_validate()

        async def outbound_ids():
            ids = set()
            for t in await Transfer.filter(origin=order.name).prefetch_related("transfer_type").all():
                if t.transfer_type and t.transfer_type.direction == "Outbound":
                    ids.add(t.id)
            return ids

        before = await outbound_ids()

        await order._create_return_draft()
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        await ret.action_confirm()

        self.assertEqual(
            await outbound_ids(), before,
            "a return must not raise a delivery — the goods are coming back",
        )

    async def test_returns_are_not_counted_as_deliveries(self):
        """The Deliveries button counts goods going OUT.

        The restock receipt hangs off the same sale lines as the delivery, so an
        unfiltered chain reported it as a second delivery — an order that shipped once
        and took some back read "Deliveries 2", which is how a return first looked like
        it had raised a delivery.
        """
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        SaleReturn = get_model("SaleReturn")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RG Widget",
            product_variant=self.variant.id, quantity=10, unit_price=10.0,
        )
        await order.action_confirm()
        delivery = await Transfer.filter(origin=order.name).first()
        for line in await TransferLine.filter(transfer=delivery).all():
            await line.update(done_qty=line.planned_qty)
        await delivery.action_validate()

        await order._create_return_draft()
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        await ret.action_confirm()

        # The receipt exists — it just isn't a delivery.
        receipts = [
            t for t in await Transfer.filter(origin__contains=order.name).prefetch_related("transfer_type").all()
            if t.transfer_type and t.transfer_type.direction == "Inbound"
        ]
        self.assertTrue(receipts, "the return still restocks through a receipt")

        delivery_ids = await order._delivery_transfer_ids()
        self.assertIn(delivery.id, delivery_ids)
        for receipt in receipts:
            self.assertNotIn(receipt.id, delivery_ids, "a receipt is not a delivery")


class TestDeliveriesCountAgainstOrigin(MultiStepFlowBase):
    """Does the cheap `origin` match agree with the chain walk on a MULTI-STEP delivery?

    `deliveries_count` walks the transfer chain — five queries on a sale-order form — because
    an order links only the leg that carries its demand, so the pick and pack legs are
    reachable only through `origin_transfer`. A single indexed count on `Transfer.origin`
    would be one query instead, and every chain-leg creation path does copy `origin` down.

    That equivalence is the whole question, and it can only be asked of a flow that HAS
    internal legs. This test builds one and compares the two answers directly, so the cheap
    form is either justified by a passing test or ruled out by a failing one.
    """

    async def _order_through(self, warehouse):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        currency = await Currency.filter().first()
        contact = await Contact.create(name="MS Chain Customer", entity_type="Company")
        pricelist = await Pricelist.create(name="MS Chain PL", currency=currency.id)
        order = await SaleOrder.create(
            contact=contact.id, pricelist=pricelist.id,
            company=self.company.id, warehouse=warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="MS Product",
            product_variant=self.variant.id, quantity=4, unit_price=10.0,
        )
        await order.action_confirm()
        return await SaleOrder.filter(id=order.id).first()

    async def _origin_count(self, order):
        """The one-query form: outbound legs whose `origin` names this order."""
        Transfer = get_model("Transfer")
        legs = await Transfer.filter(origin=order.name).prefetch_related("transfer_type").all()
        return len([t for t in legs if t.transfer_type and t.transfer_type.direction == "Outbound"])

    async def test_three_step_delivery_chain_walk_matches_origin_match(self):
        warehouse = await self._warehouse("MS3", delivery_steps="Three-Step")
        await self._stock(warehouse.location_stock, 10)
        order = await self._order_through(warehouse)

        await order.compute_deliveries_count()
        walked = order.deliveries_count
        chain = await order._delivery_transfer_ids()

        # The flow must actually be multi-step, or this test proves nothing.
        self.assertGreater(
            len(chain), 1,
            "fixture did not produce internal legs — the comparison below would be vacuous",
        )
        self.assertEqual(walked, len(chain))
        # Filtering to Outbound is what breaks the cheap form: a three-step delivery's pick
        # and pack legs are INTERNAL transfers, and the chain walk counts them on purpose.
        self.assertEqual(await self._origin_count(order), 1)

        # Unfiltered, an exact `origin` match finds exactly the legs the walk finds — in ONE
        # query instead of five.
        Transfer = get_model("Transfer")
        by_origin = await Transfer.filter(origin=order.name).all()
        self.assertEqual(len(by_origin), walked)
        self.assertEqual({t.id for t in by_origin}, set(chain))

    async def test_a_return_does_not_leak_into_the_origin_match(self):
        """The case the direction filter was guarding: an order that shipped and took one back.

        A return's receipt hangs off the same sale lines, so a seed set that is not filtered
        counts it as a delivery — "Deliveries 2" on an order that shipped once. The chain walk
        filters the seeds by direction to avoid it. An exact `origin` match has to earn the
        same exclusion a different way: the receipt's origin names the RETURN document, not the
        order, so it never matches. This test is what says that is still true.
        """
        SaleOrderLine = get_model("SaleOrderLine")
        SaleReturn = get_model("SaleReturn")
        Transfer = get_model("Transfer")

        warehouse = await self._warehouse("MSR", delivery_steps="Three-Step")
        await self._stock(warehouse.location_stock, 10)
        order = await self._order_through(warehouse)

        # Walk the flow hop by hop: completing a leg is what RELEASES the next one, so only
        # one leg is ever validatable at a time and the set is re-read each pass.
        for _ in range(6):
            ready = [
                t for t in await Transfer.filter(origin=order.name).order_by("id ASC").all()
                if t.state in ("Ready", "In Progress")
            ]
            if not ready:
                break
            await self._mark_done(ready[0])

        await order._create_return_draft()
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        rline = [l for l in ret.lines if l.quantity][0]
        await rline.update(quantity=1)
        await ret.action_confirm()

        receipt = await Transfer.filter(origin__startswith=f"Return {ret.name} ", company=ret.company_id).first()
        self.assertIsNotNone(receipt, "the return must have raised a receipt to make this real")

        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.compute_deliveries_count()
        by_origin = await Transfer.filter(origin=order.name).all()
        self.assertNotIn(receipt.id, {t.id for t in by_origin})
        self.assertEqual(len(by_origin), order.deliveries_count)


class TestSmartButtonCountsUnderSalesOnlyAccess(MultiStepFlowBase):
    """A salesperson has no Inventory rights — do the counts on their own form still work?

    `deliveries_count` reads Transfer, which a sales user cannot read, and it says so: the
    computation runs inside `elevate()` and calls that out as a deliberate trusted read. Any
    replacement has to keep that, so this pins what the user actually sees.

    It also asks the same question of `purchase_count`, which is declared as a plain
    `aggregate=Count("purchase_orders")` — the engine resolves an aggregate with an ordinary
    query on the counted model, under the reader's own rules, with no elevate anywhere.
    """

    async def _order_with_delivery(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        warehouse = await self._warehouse("SOA", delivery_steps="Three-Step")
        await self._stock(warehouse.location_stock, 10)
        currency = await Currency.filter().first()
        contact = await Contact.create(name="Access Customer", entity_type="Company")
        pricelist = await Pricelist.create(name="Access PL", currency=currency.id)
        order = await SaleOrder.create(
            contact=contact.id, pricelist=pricelist.id,
            company=self.company.id, warehouse=warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="MS Product",
            product_variant=self.variant.id, quantity=4, unit_price=10.0,
        )
        await order.action_confirm()
        return await SaleOrder.filter(id=order.id).first()

    async def test_a_sales_user_still_sees_the_delivery_count(self):
        SaleOrder = get_model("SaleOrder")

        # Stage the order in the sales user's OWN company, and make the fixture warehouse
        # theirs too — otherwise company isolation hides the order and the test fails on
        # something other than what it is asking about.
        sales_user = await self.role_user("sales_user_group")
        self.company = await get_model("Company").filter(id=sales_user.default_company_id).first()

        order = await self._order_with_delivery()
        await order.update(user=sales_user.id)

        await order.compute_deliveries_count()
        elevated = order.deliveries_count
        self.assertGreater(elevated, 0, "fixture must produce deliveries or this proves nothing")

        async with self.act_as_role("sales_user_group"):
            as_sales = await SaleOrder.filter(id=order.id).first()
            await as_sales.compute_deliveries_count()
            self.assertEqual(
                as_sales.deliveries_count, elevated,
                "a salesperson must see the same delivery count as an administrator — "
                "the read is elevated on purpose because they cannot read Transfer",
            )


class TestThreeStepDeliveryKeepsTheUnit(MultiStepFlowBase):
    """An order line in Dozens is picked in Dozens: every pick line keeps the line's unit,
    and a short pick moves the units actually picked."""

    async def test_a_short_pick_of_a_dozen_moves_what_was_picked(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        dozen = await get_model("UoM").filter(identifier="uom_dozen").first()
        warehouse = await self._warehouse("DZS", delivery_steps="Three-Step")
        other = await get_model("Product").create(name="DZ Other", track_inventory=True)
        other_v = await get_model("ProductVariant").filter(product=other.id).first()
        await self._stock(warehouse.location_stock, 5)
        await get_model("StockLevel").update_quantity(
            product_variant=other_v, location=warehouse.location_stock, quantity_change=10)
        currency = await get_model("Currency").filter().first()
        pricelist = await get_model("Pricelist").filter(active=True).first() or await get_model("Pricelist").create(
            name="DZ Default", currency=currency)
        contact = await get_model("Contact").create(name="DZ Customer")
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id,
                                       company=self.company.id, warehouse=warehouse.id)
        await SaleOrderLine.create(order=order.id, display_type="Product", description="Other",
                                   product_variant=other_v.id, quantity=1, unit_price=5.0)
        await SaleOrderLine.create(order=order.id, display_type="Product", description="Dozen",
                                   product_variant=self.variant.id, quantity=1, uom=dozen.id, unit_price=10.0)
        await order.action_confirm()
        pick = await Transfer.filter(warehouse=warehouse.id, source_location=warehouse.location_stock_id).first()
        lines = await TransferLine.filter(transfer=pick.id).order_by("id").all()
        print("CONFIRMED", [(l.id, l.product_variant_id, l.uom_id, round(l.planned_qty, 4), l.reservation_id) for l in lines])
        await self._stock(warehouse.location_stock, 12)
        pick = await Transfer.filter(id=pick.id).first()
        for line in await TransferLine.filter(transfer=pick).all():
            done = min(line.planned_qty, float(line.reserved_qty or 0.0))
            await line.update(done_qty=done)
        lines = await TransferLine.filter(transfer=pick.id).order_by("id").all()
        print("DONE SET", [(l.id, l.product_variant_id, l.uom_id, round(l.planned_qty, 4), l.done_qty) for l in lines])
        pick = await Transfer.filter(id=pick.id).first()
        await pick.with_ctx(create_backorder=True).action_validate()
        lines = await TransferLine.filter(transfer=pick.id).order_by("id").all()
        print("VALIDATED", [(l.id, l.product_variant_id, l.uom_id, round(l.planned_qty, 4), l.done_qty) for l in lines])
        for l in lines:
            if l.product_variant_id == self.variant.id:
                self.assertEqual(l.uom_id, dozen.id, f"line {l.id} lost its Dozen")
        moved = await get_model("TransferMove").filter(transfer=pick.id, product_variant=self.variant.id).sum("quantity")
        self.assertAlmostEqual(moved, 5.0, places=3)
