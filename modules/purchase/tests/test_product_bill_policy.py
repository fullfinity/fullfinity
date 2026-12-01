# SPDX-License-Identifier: Apache-2.0
"""
Tests for the per-product billing policy override.

A product's own `bill_policy` decides the billing basis for its lines, whatever
the purchase order says. "Follow the Purchase Order" (the default) means the
product states no opinion, so the line takes the order's policy — that fallback
is what keeps an existing catalogue behaving exactly as it did before the field
existed.

Covers PurchaseOrderLine.bill_policy resolution, the qty_to_bill it drives and
the order-level bill_status rollup — in base purchase, where only ordered
quantities are knowable. The receipt-driven half lives in purchase_inventory's
tests.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase -k test_product_bill_policy
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ProductBillPolicyTestBase(TestCase):
    """Otherwise identical products: one following the order, two pinned."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        cls.currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        cls.vendor = await Contact.create(name="Product Bill Policy Vendor", is_vendor=True)

        # The default — follows whatever the order says.
        cls.neutral_product = await Product.create(name="Bill Policy Neutral Product", track_inventory=False)
        cls.neutral_variant = await ProductVariant.filter(product=cls.neutral_product.id).first()

        # Always billed against the receipt, however the order is set.
        cls.received_product = await Product.create(
            name="Bill Policy Received Product",
            track_inventory=False,
            bill_policy="Received Quantities",
        )
        cls.received_variant = await ProductVariant.filter(product=cls.received_product.id).first()

        # Always billed as ordered (a licence, a retainer).
        cls.ordered_product = await Product.create(
            name="Bill Policy Ordered Product",
            track_inventory=False,
            bill_policy="Ordered Quantities",
        )
        cls.ordered_variant = await ProductVariant.filter(product=cls.ordered_product.id).first()

    async def _order_with_line(self, variant, order_policy, quantity=10.0):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        order = await PurchaseOrder.create(
            vendor=self.vendor.id,
            currency=self.currency.id,
            date=date.today(),
            bill_policy=order_policy,
        )
        line = await PurchaseOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=variant.id,
            quantity=quantity,
            unit_price=5.0,
        )
        await order.action_confirm()
        return order, line

    async def _reread(self, order, line):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        return (
            await PurchaseOrder.filter(id=order.id).first(),
            await PurchaseOrderLine.filter(id=line.id).first(),
        )


class TestProductBillPolicyResolution(ProductBillPolicyTestBase):
    """PurchaseOrderLine.bill_policy precedence: product → order."""

    async def test_a_new_product_follows_the_order_by_default(self):
        """The default is the named "no opinion" value — never an empty cell that reads
        as unconfigured, and never a real policy that would make the order's setting dead."""
        Product = get_model("Product")
        product = await Product.filter(id=self.neutral_product.id).first()
        self.assertEqual(product.bill_policy, "Follow the Purchase Order")

    async def test_product_policy_overrides_ordered_order(self):
        order, line = await self._order_with_line(self.received_variant, "Ordered Quantities")
        _, line = await self._reread(order, line)
        self.assertEqual(await line.bill_policy(), "Received Quantities")

    async def test_product_policy_overrides_received_order(self):
        order, line = await self._order_with_line(self.ordered_variant, "Received Quantities")
        _, line = await self._reread(order, line)
        self.assertEqual(await line.bill_policy(), "Ordered Quantities")

    async def test_following_product_takes_the_orders_policy(self):
        for order_policy in ("Ordered Quantities", "Received Quantities"):
            order, line = await self._order_with_line(self.neutral_variant, order_policy)
            _, line = await self._reread(order, line)
            self.assertEqual(await line.bill_policy(), order_policy)


class TestVariantProxiesTheProductSetting(ProductBillPolicyTestBase):
    """The variant form is where a purchase order line lands, so the setting is answerable there."""

    async def test_variant_reads_the_products_policy(self):
        ProductVariant = get_model("ProductVariant")
        variant = await ProductVariant.filter(id=self.received_variant.id).first()
        self.assertEqual(variant.bill_policy, "Received Quantities")

    async def test_writing_on_the_variant_writes_the_product(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        product = await Product.create(name="Bill Policy Proxy Product", track_inventory=False)
        variant = await ProductVariant.filter(product=product.id).first()

        await variant.update(bill_policy="Received Quantities")

        product = await Product.filter(id=product.id).first()
        self.assertEqual(product.bill_policy, "Received Quantities")


class TestProductBillPolicyDrivesQuantities(ProductBillPolicyTestBase):
    """Base purchase knows only what was ordered, so an ordered product is billable in
    full whatever the order says — and the line, the order's status and the wizard's
    seam all agree, because they share one answer."""

    async def test_ordered_product_on_received_order_is_billable_in_full(self):
        order, line = await self._order_with_line(self.ordered_variant, "Received Quantities")
        order, line = await self._reread(order, line)

        self.assertAlmostEqual(float(line.qty_to_bill or 0), 10.0, places=2)
        self.assertAlmostEqual(await order._get_billable_qty(line), 10.0, places=2)
        self.assertEqual(order.bill_status, "To Bill")
