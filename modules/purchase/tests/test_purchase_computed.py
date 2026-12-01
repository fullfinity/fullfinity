# SPDX-License-Identifier: Apache-2.0
"""
Tests for PurchaseOrder and PurchaseOrderLine computed fields.

Tests:
- PurchaseOrder.compute_totals (subtotal, total_tax, total)
- PurchaseOrder.compute_bill_status (Nothing to Bill / To Bill)
- PurchaseOrderLine.compute_amounts (subtotal, price_total with tax/discount)
- PurchaseOrderLine.compute_qty_to_bill (quantity - qty_billed)
- PurchaseOrderLine.compute_qty_billed (defaults to 0)

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module purchase -k "test_purchase_computed"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class PurchaseComputedTestBase(TestCase):
    """Base class with shared setup for purchase computed field tests."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Product = get_model("Product")
        Tax = get_model("Tax")

        cls.currency = await Currency.filter(name__eq="USD").first()
        if not cls.currency:
            cls.currency = await Currency.filter().first()

        cls.vendor = await Contact.create(
            name="Purchase Computed Test Vendor",
            is_vendor=True,
        )

        cls.product = await Product.create(
            name="PO Computed Test Product",
            track_inventory=False,
        )
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

        cls.tax_10 = await Tax.filter(rate__eq=10).first()
        if not cls.tax_10:
            cls.tax_10 = await Tax.create(
                name="Test Purchase Tax 10%",
                rate=10.0,
                computation_method="Exclusive",
                applies_on="Both",
            )


class TestPurchaseOrderBillStatus(PurchaseComputedTestBase):
    """Test PurchaseOrder.compute_bill_status logic."""

    async def test_bill_status_rfq_state(self):
        """RFQ state → Nothing to Bill."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=5,
            unit_price=100.0,
        )
        await po.compute_bill_status()
        self.assertEqual(po.bill_status, "Nothing to Bill")

    async def test_bill_status_confirmed_to_bill(self):
        """Confirmed PO → To Bill."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=5,
            unit_price=100.0,
        )
        await po.action_confirm()
        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertEqual(po.bill_status, "To Bill")

    async def test_bill_status_cancelled(self):
        """Cancelled PO → Nothing to Bill."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=5,
            unit_price=100.0,
        )
        await po.action_confirm()
        await po.action_cancel()
        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertEqual(po.bill_status, "Nothing to Bill")


class TestPurchaseOrderLineTotals(PurchaseComputedTestBase):
    """Test PurchaseOrderLine.compute_amounts."""

    async def test_line_subtotal_basic(self):
        """subtotal = quantity * unit_price."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        line = await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=3,
            unit_price=200.0,
        )
        self.assertAlmostEqual(float(line.subtotal or 0), 600.0, places=2)

    async def test_line_subtotal_with_discount(self):
        """subtotal = quantity * unit_price * (1 - discount/100)."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        line = await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=4,
            unit_price=100.0,
            discount=25.0,
        )
        self.assertAlmostEqual(float(line.subtotal or 0), 300.0, places=2)

    async def test_section_line_zero_totals(self):
        """Section lines have 0 subtotal and price_total."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        line = await PurchaseOrderLine.create(
            order=po.id,
            display_type="Section",
            description="Section Header",
        )
        self.assertAlmostEqual(float(line.subtotal or 0), 0.0, places=2)
        self.assertAlmostEqual(float(line.price_total or 0), 0.0, places=2)

    async def test_line_price_total_with_tax(self):
        """price_total includes tax amount."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        if not self.variant or not self.tax_10:
            self.skipTest("product variant or 10% tax fixture missing")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        line = await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=1,
            unit_price=100.0,
            taxes=[["link", self.tax_10.id]],
        )
        self.assertGreater(float(line.price_total or 0), float(line.subtotal or 0))


class TestPurchaseOrderLineQtyToBill(PurchaseComputedTestBase):
    """Test PurchaseOrderLine.compute_qty_to_bill."""

    async def test_qty_billed_default_zero(self):
        """qty_billed defaults to 0."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        line = await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=5,
            unit_price=100.0,
        )
        self.assertAlmostEqual(float(line.qty_billed or 0), 0.0, places=2)

    async def test_qty_to_bill_equals_quantity(self):
        """qty_to_bill = quantity when nothing billed."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        line = await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=10,
            unit_price=50.0,
        )
        self.assertAlmostEqual(float(line.qty_to_bill or 0), 10.0, places=2)


class TestPurchaseOrderTotalsComputed(PurchaseComputedTestBase):
    """Test PurchaseOrder.compute_totals aggregation."""

    async def test_order_subtotal_sums_lines(self):
        """Order subtotal = sum of product line subtotals."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Line 1",
            product_variant=self.variant.id,
            quantity=2,
            unit_price=100.0,
        )
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Line 2",
            product_variant=self.variant.id,
            quantity=3,
            unit_price=50.0,
        )
        po = await PurchaseOrder.filter(id=po.id).first()
        # 200 + 150 = 350
        self.assertAlmostEqual(float(po.subtotal or 0), 350.0, places=2)

    async def test_order_total_equals_subtotal_no_tax(self):
        """Order total = subtotal when no taxes."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=5,
            unit_price=40.0,
        )
        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertAlmostEqual(float(po.subtotal or 0), 200.0, places=2)
        self.assertAlmostEqual(float(po.total or 0), 200.0, places=2)
        self.assertAlmostEqual(float(po.total_tax or 0), 0.0, places=2)

    async def test_order_excludes_section_note_lines(self):
        """Sections and notes don't affect order totals."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Section",
            description="Section",
        )
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Product",
            product_variant=self.variant.id,
            quantity=1,
            unit_price=300.0,
        )
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Note",
            description="Note text",
        )
        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertAlmostEqual(float(po.subtotal or 0), 300.0, places=2)

    async def test_empty_order_zero_totals(self):
        """An order with no lines has zero totals."""
        PurchaseOrder = get_model("PurchaseOrder")

        po = await PurchaseOrder.create(vendor=self.vendor.id)
        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertAlmostEqual(float(po.subtotal or 0), 0.0, places=2)
        self.assertAlmostEqual(float(po.total or 0), 0.0, places=2)
