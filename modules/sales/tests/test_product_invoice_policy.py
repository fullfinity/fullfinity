# SPDX-License-Identifier: Apache-2.0
"""
Tests for the per-product invoicing policy override.

A product's own `invoice_policy` decides the billing basis for its lines,
whatever the order says. "Follow the Sales Order" (the default) means the
product states no opinion, so the line takes the order's policy — that fallback
is what keeps an existing catalogue behaving exactly as it did before the field
existed.

Covers SaleOrderLine.invoice_policy resolution, the qty_to_invoice it drives,
and the order-level invoice_status rollup.

Run with:
    ./fullfinity-server -c config.yaml test --module sales
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ProductInvoicePolicyTestBase(TestCase):
    """Otherwise identical products: one following the order, two pinned."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        cls.currency = await Currency.filter(name__eq="USD").first() or await Currency.filter().first()
        cls.contact = await Contact.create(name="Product Policy Test Customer")
        cls.pricelist = await Pricelist.filter(active=True).first()
        if not cls.pricelist:
            cls.pricelist = await Pricelist.create(name="Default", currency=cls.currency)

        # The default — follows whatever the order says.
        cls.neutral_product = await Product.create(name="Policy Neutral Product", track_inventory=False)
        cls.neutral_variant = await ProductVariant.filter(product=cls.neutral_product.id).first()

        # Always bills what was delivered, however the order is set.
        cls.delivered_product = await Product.create(
            name="Policy Delivered Product",
            track_inventory=False,
            invoice_policy="Delivered Quantities",
        )
        cls.delivered_variant = await ProductVariant.filter(product=cls.delivered_product.id).first()

        # Always bills what was ordered (a prepaid / fixed-price item).
        cls.ordered_product = await Product.create(
            name="Policy Ordered Product",
            track_inventory=False,
            invoice_policy="Ordered Quantities",
        )
        cls.ordered_variant = await ProductVariant.filter(product=cls.ordered_product.id).first()

    async def _order_with_line(self, variant, order_policy, quantity=10.0, **line_vals):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
            invoice_policy=order_policy,
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=variant.id,
            quantity=quantity,
            unit_price=50.0,
            **line_vals,
        )
        await order.action_confirm()
        return order, line

    async def _reread(self, order, line):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        return (
            await SaleOrder.filter(id=order.id).first(),
            await SaleOrderLine.filter(id=line.id).first(),
        )


class TestProductPolicyResolution(ProductInvoicePolicyTestBase):
    """SaleOrderLine.invoice_policy precedence: product → timesheets → order."""

    async def test_product_policy_overrides_ordered_order(self):
        """A Delivered product bills delivered even on an Ordered order."""
        order, line = await self._order_with_line(self.delivered_variant, "Ordered Quantities")
        _, line = await self._reread(order, line)

        self.assertEqual(await line.invoice_policy(), "Delivered Quantities")
        self.assertTrue(await line.invoice_on_delivered())

    async def test_product_policy_overrides_delivered_order(self):
        """An Ordered product bills ordered even on a Delivered order."""
        order, line = await self._order_with_line(self.ordered_variant, "Delivered Quantities")
        _, line = await self._reread(order, line)

        self.assertEqual(await line.invoice_policy(), "Ordered Quantities")
        self.assertFalse(await line.invoice_on_delivered())

    async def test_a_new_product_follows_the_order_by_default(self):
        """The default is the named "no opinion" value — never an empty cell that reads
        as unconfigured, and never a real policy that would make the order's setting dead."""
        Product = get_model("Product")
        product = await Product.filter(id=self.neutral_product.id).first()
        self.assertEqual(product.invoice_policy, "Follow the Sales Order")

    async def test_following_product_takes_the_orders_policy(self):
        """No product opinion → the order decides, as before the field existed."""
        for order_policy in ("Ordered Quantities", "Delivered Quantities"):
            order, line = await self._order_with_line(self.neutral_variant, order_policy)
            _, line = await self._reread(order, line)
            self.assertEqual(await line.invoice_policy(), order_policy)

    async def test_timesheet_line_bills_delivered_when_product_is_silent(self):
        """A timesheet-tracked line still defaults to delivered on an Ordered order."""
        order, line = await self._order_with_line(
            self.neutral_variant, "Ordered Quantities", delivery_source="Timesheets"
        )
        _, line = await self._reread(order, line)

        self.assertEqual(await line.invoice_policy(), "Delivered Quantities")

    async def test_product_policy_beats_timesheet_default(self):
        """A prepaid/fixed-price service bills ordered despite tracking time."""
        order, line = await self._order_with_line(
            self.ordered_variant, "Delivered Quantities", delivery_source="Timesheets"
        )
        _, line = await self._reread(order, line)

        self.assertEqual(await line.invoice_policy(), "Ordered Quantities")


class TestVariantProxiesTheProductSetting(ProductInvoicePolicyTestBase):
    """The variant form is where a sales order line lands, so the setting is answerable there."""

    async def test_variant_reads_the_products_policy(self):
        ProductVariant = get_model("ProductVariant")
        variant = await ProductVariant.filter(id=self.delivered_variant.id).first()
        self.assertEqual(variant.invoice_policy, "Delivered Quantities")

    async def test_writing_on_the_variant_writes_the_product(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        product = await Product.create(name="Policy Proxy Product", track_inventory=False)
        variant = await ProductVariant.filter(product=product.id).first()

        await variant.update(invoice_policy="Delivered Quantities")

        product = await Product.filter(id=product.id).first()
        self.assertEqual(product.invoice_policy, "Delivered Quantities")


class TestProductPolicyDrivesQuantities(ProductInvoicePolicyTestBase):
    """The resolved policy is what qty_to_invoice and invoice_status key off."""

    async def test_delivered_product_on_ordered_order_invoices_nothing_until_delivery(self):
        order, line = await self._order_with_line(self.delivered_variant, "Ordered Quantities")
        order, line = await self._reread(order, line)

        self.assertAlmostEqual(float(line.qty_to_invoice or 0), 0.0, places=2)
        self.assertEqual(order.invoice_status, "Nothing to Invoice")

        await line.update(qty_delivered=4)
        order, line = await self._reread(order, line)

        self.assertAlmostEqual(float(line.qty_to_invoice or 0), 4.0, places=2)
        self.assertEqual(order.invoice_status, "To Invoice")

    async def test_ordered_product_on_delivered_order_invoices_the_full_quantity(self):
        order, line = await self._order_with_line(self.ordered_variant, "Delivered Quantities")
        order, line = await self._reread(order, line)

        self.assertAlmostEqual(float(line.qty_to_invoice or 0), 10.0, places=2)
        self.assertEqual(order.invoice_status, "To Invoice")

    async def test_mixed_order_bills_each_line_on_its_own_basis(self):
        """One order, two products, two bases — the rollup respects both."""
        SaleOrderLine = get_model("SaleOrderLine")
        order, ordered_line = await self._order_with_line(self.ordered_variant, "Delivered Quantities")
        delivered_line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Delivered item",
            product_variant=self.delivered_variant.id,
            quantity=6,
            unit_price=50.0,
        )

        order, ordered_line = await self._reread(order, ordered_line)
        delivered_line = await SaleOrderLine.filter(id=delivered_line.id).first()

        self.assertAlmostEqual(float(ordered_line.qty_to_invoice or 0), 10.0, places=2)
        self.assertAlmostEqual(float(delivered_line.qty_to_invoice or 0), 0.0, places=2)
        self.assertEqual(order.invoice_status, "To Invoice")
