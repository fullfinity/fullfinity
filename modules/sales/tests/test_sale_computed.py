"""
Tests for SaleOrder and SaleOrderLine computed fields.

Tests:
- SaleOrder.compute_totals (subtotal, total_tax, total aggregation)
- SaleOrder.compute_invoice_status (Nothing to Invoice / To Invoice)
- SaleOrder.compute_amount_due (total - gift_card_amount)
- SaleOrderLine.compute_amounts (subtotal, price_total with tax/discount)
- SaleOrderLine.compute_qty_to_invoice (Ordered policy)
- SaleOrderLine.compute_qty_invoiced (defaults to 0)

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module sales -k "test_sale_computed"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class SaleComputedTestBase(TestCase):
    """Base class with shared setup for sale computed field tests."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")
        Tax = get_model("Tax")

        cls.currency = await Currency.filter(name__eq="USD").first()
        if not cls.currency:
            cls.currency = await Currency.filter().first()

        cls.contact = await Contact.create(name="Sale Computed Test Customer")

        cls.pricelist = await Pricelist.filter(active=True).first()
        if not cls.pricelist:
            cls.pricelist = await Pricelist.create(name="Default", currency=cls.currency)

        cls.product = await Product.create(name="Computed Test Product", product_type="Service")
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

        cls.tax_10 = await Tax.filter(rate__eq=10).first()
        if not cls.tax_10:
            cls.tax_10 = await Tax.create(
                name="Test Sales Tax 10%",
                rate=10.0,
                computation_method="Exclusive",
                applies_on="Both",
            )


class TestSaleOrderInvoiceStatus(SaleComputedTestBase):
    """Test SaleOrder.compute_invoice_status logic."""

    async def test_invoice_status_quote_state(self):
        """Quote state → Nothing to Invoice."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=5,
            unit_price=100.0,
        )
        await order.compute_invoice_status()
        self.assertEqual(order.invoice_status, "Nothing to Invoice")

    async def test_invoice_status_confirmed_to_invoice(self):
        """Confirmed with Ordered policy → To Invoice."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
            invoice_policy="Ordered Quantities",
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=5,
            unit_price=100.0,
        )
        await order.action_confirm()
        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.invoice_status, "To Invoice")

    async def test_invoice_status_cancelled(self):
        """Cancelled state → Nothing to Invoice."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=5,
            unit_price=100.0,
        )
        await order.action_confirm()
        await order.action_cancel()
        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.invoice_status, "Nothing to Invoice")


class TestSaleOrderAmountDue(SaleComputedTestBase):
    """Test SaleOrder.compute_amount_due."""

    async def test_amount_due_equals_total_no_gift_card(self):
        """amount_due = total when no gift cards applied."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=2,
            unit_price=50.0,
        )
        order = await SaleOrder.filter(id=order.id).first()
        self.assertAlmostEqual(
            float(order.amount_due or 0),
            float(order.total or 0),
            places=2,
        )

    async def test_amount_due_non_negative(self):
        """amount_due is never negative."""
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        order = await SaleOrder.filter(id=order.id).first()
        self.assertGreaterEqual(float(order.amount_due or 0), 0.0)


class TestSaleOrderLineTotals(SaleComputedTestBase):
    """Test SaleOrderLine.compute_amounts."""

    async def test_line_subtotal_basic(self):
        """subtotal = quantity * unit_price."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=3,
            unit_price=200.0,
        )
        self.assertAlmostEqual(float(line.subtotal or 0), 600.0, places=2)

    async def test_line_subtotal_with_discount(self):
        """subtotal = quantity * unit_price * (1 - discount/100)."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=4,
            unit_price=100.0,
            discount=25.0,
        )
        self.assertAlmostEqual(float(line.subtotal or 0), 300.0, places=2)

    async def test_section_line_zero_totals(self):
        """Section/Note lines have 0 subtotal and price_total."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Section",
            description="Section Header",
        )
        self.assertAlmostEqual(float(line.subtotal or 0), 0.0, places=2)
        self.assertAlmostEqual(float(line.price_total or 0), 0.0, places=2)

    async def test_line_price_total_with_tax(self):
        """price_total includes tax amount."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant or not self.tax_10:
            self.skipTest("product variant or 10% tax fixture missing")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=1,
            unit_price=100.0,
            taxes=[["L", self.tax_10.id]],
        )
        # With 10% tax, price_total should be > subtotal
        self.assertGreater(float(line.price_total or 0), float(line.subtotal or 0))

    async def test_line_100_percent_discount(self):
        """100% discount results in 0 subtotal."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=5,
            unit_price=100.0,
            discount=100.0,
        )
        self.assertAlmostEqual(float(line.subtotal or 0), 0.0, places=2)


class TestSaleOrderLineQtyToInvoice(SaleComputedTestBase):
    """Test SaleOrderLine.compute_qty_to_invoice."""

    async def test_qty_to_invoice_ordered_policy(self):
        """With Ordered policy, qty_to_invoice = quantity after confirm."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
            invoice_policy="Ordered Quantities",
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=10,
            unit_price=50.0,
        )
        await order.action_confirm()
        line = await SaleOrderLine.filter(id=line.id).first()
        self.assertAlmostEqual(float(line.qty_to_invoice or 0), 10.0, places=2)

    async def test_qty_invoiced_default_zero(self):
        """qty_invoiced defaults to 0."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=5,
            unit_price=100.0,
        )
        self.assertAlmostEqual(float(line.qty_invoiced or 0), 0.0, places=2)


class TestSaleOrderTotalsComputed(SaleComputedTestBase):
    """Test SaleOrder.compute_totals aggregation."""

    async def test_order_subtotal_sums_lines(self):
        """Order subtotal = sum of product line subtotals."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Line 1",
            product_variant=self.variant.id,
            quantity=2,
            unit_price=100.0,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Line 2",
            product_variant=self.variant.id,
            quantity=3,
            unit_price=50.0,
        )
        order = await SaleOrder.filter(id=order.id).first()
        # 200 + 150 = 350
        self.assertAlmostEqual(float(order.subtotal or 0), 350.0, places=2)

    async def test_order_total_equals_subtotal_no_tax(self):
        """Order total = subtotal when no taxes."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=5,
            unit_price=40.0,
        )
        order = await SaleOrder.filter(id=order.id).first()
        self.assertAlmostEqual(float(order.subtotal or 0), 200.0, places=2)
        self.assertAlmostEqual(float(order.total or 0), 200.0, places=2)
        self.assertAlmostEqual(float(order.total_tax or 0), 0.0, places=2)

    async def test_order_excludes_section_note_lines(self):
        """Sections and notes don't affect order totals."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Section",
            description="Section A",
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Product",
            product_variant=self.variant.id,
            quantity=1,
            unit_price=300.0,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Note",
            description="A note",
        )
        order = await SaleOrder.filter(id=order.id).first()
        self.assertAlmostEqual(float(order.subtotal or 0), 300.0, places=2)

    async def test_empty_order_zero_totals(self):
        """An order with no lines has zero totals."""
        SaleOrder = get_model("SaleOrder")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        order = await SaleOrder.filter(id=order.id).first()
        self.assertAlmostEqual(float(order.subtotal or 0), 0.0, places=2)
        self.assertAlmostEqual(float(order.total or 0), 0.0, places=2)
