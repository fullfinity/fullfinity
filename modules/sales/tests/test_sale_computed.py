# SPDX-License-Identifier: Apache-2.0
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

from fullfinity.engine.testing import TestCase, summary_rows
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

        cls.product = await Product.create(name="Computed Test Product", track_inventory=False)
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
            taxes=[["link", self.tax_10.id]],
        )
        # With 10% tax, price_total should be > subtotal
        self.assertGreater(float(line.price_total or 0), float(line.subtotal or 0))

    async def test_line_with_inclusive_tax_is_not_taxed_twice(self):
        """A tax-inclusive price already holds the tax: 120 at 20% inclusive is 100 net
        + 20 tax = 120, not 120 + 20. The order header follows its lines."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        inclusive = await get_model("Tax").create(
            name="Test VAT 20% Included", rate=20.0, computation_method="Inclusive", applies_on="Both"
        )
        payable = await get_model("Account").resolve_role("tax_payable", required=True)
        await get_model("TaxDistribution").create(
            tax=inclusive.id, account=payable.id, refund_account=payable.id, percentage=100.0
        )
        order = await SaleOrder.create(contact=self.contact.id, pricelist=self.pricelist.id)
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=1,
            unit_price=120.0,
            taxes=[["link", inclusive.id]],
        )
        self.assertAlmostEqual(float(line.subtotal), 100.0, places=2)
        self.assertAlmostEqual(float(line.price_total), 120.0, places=2)
        order = await SaleOrder.filter(id=order.id).first()
        self.assertAlmostEqual(float(order.subtotal), 100.0, places=2)
        self.assertAlmostEqual(float(order.total_tax), 20.0, places=2)
        self.assertAlmostEqual(float(order.total), 120.0, places=2)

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

    async def test_qty_to_invoice_delivered_policy_uses_manual_delivered_qty(self):
        """With Delivered policy in base Sales, users can record delivered qty manually."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
            invoice_policy="Delivered Quantities",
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

        await line.update(qty_delivered=4)
        line = await SaleOrderLine.filter(id=line.id).first()
        order = await SaleOrder.filter(id=order.id).first()

        self.assertAlmostEqual(float(line.qty_delivered or 0), 4.0, places=2)
        self.assertAlmostEqual(float(line.qty_to_invoice or 0), 4.0, places=2)
        self.assertEqual(order.invoice_status, "To Invoice")

    async def test_confirmed_order_allows_delivered_qty_line_edit(self):
        """Confirmed orders allow delivered quantity edits through their order lines."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
            invoice_policy="Delivered Quantities",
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

        await order.update(lines=[["edit", line.id, {"qty_delivered": 6}]])
        line = await SaleOrderLine.filter(id=line.id).first()

        self.assertAlmostEqual(float(line.qty_delivered or 0), 6.0, places=2)

    async def test_over_delivery_flag_and_indicator(self):
        """Delivering beyond ordered flags the line and reads red on its indicator."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
            invoice_policy="Delivered Quantities",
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

        # Within ordered quantity: not flagged; the indicator reads partial.
        await line.update(qty_delivered=8)
        line = await SaleOrderLine.filter(id=line.id).first()
        # Force the non-stored presentation field to hydrate.
        await line.hydrate_calculated_fields(only_fields={"fulfillment_summary"})
        self.assertFalse(line.over_delivered)
        self.assertEqual(line.fulfillment_summary["status"], "Partially Delivered")
        self.assertNotEqual(line.fulfillment_summary["color"], "red")

        # Over the ordered quantity: flagged, and the indicator turns red.
        await line.update(qty_delivered=12)
        line = await SaleOrderLine.filter(id=line.id).first()
        await line.hydrate_calculated_fields(only_fields={"fulfillment_summary"})
        self.assertTrue(line.over_delivered)
        self.assertEqual(line.fulfillment_summary["status"], "Over-delivered")
        self.assertEqual(line.fulfillment_summary["color"], "red")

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


class TestSaleOrderLineFulfillmentSummary(SaleComputedTestBase):
    """SaleOrderLine.compute_fulfillment_summary — the payload behind the line's
    fulfillment indicator (one icon in place of the Delivered/Invoiced columns)."""

    async def _line(self, quantity=10, display_type="Product", confirm=True):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
            invoice_policy="Delivered Quantities",
        )
        vals = {
            "order": order.id,
            "display_type": display_type,
            "description": "Fulfillment test",
            "quantity": quantity,
            "unit_price": 25.0,
        }
        if display_type == "Product":
            vals["product_variant"] = self.variant.id
        line = await SaleOrderLine.create(**vals)
        if confirm:
            await order.action_confirm()
        return order, line

    async def _summary(self, line):
        SaleOrderLine = get_model("SaleOrderLine")
        fresh = await SaleOrderLine.filter(id=line.id).first()
        await fresh.hydrate_calculated_fields(only_fields={"fulfillment_summary"})
        return fresh.fulfillment_summary

    async def test_quote_line_has_no_summary(self):
        """Nothing has shipped or been billed on a quote — the indicator stays blank."""
        _, line = await self._line(confirm=False)
        self.assertIsNone(await self._summary(line))

    async def test_section_line_has_no_summary(self):
        """Sections/notes carry no quantities, so they carry no indicator."""
        _, line = await self._line(display_type="Section", confirm=True)
        self.assertIsNone(await self._summary(line))

    async def test_confirmed_undelivered_line_reads_nothing_delivered(self):
        _, line = await self._line()
        summary = await self._summary(line)
        self.assertEqual(summary["status"], "Nothing Delivered")
        self.assertEqual(summary["color"], "gray")
        rows = summary_rows(summary)
        self.assertAlmostEqual(float(rows["Ordered"]), 10.0, places=2)
        self.assertAlmostEqual(float(rows["Delivered"]), 0.0, places=2)
        self.assertAlmostEqual(float(rows["To deliver"]), 10.0, places=2)
        self.assertAlmostEqual(float(rows["Invoiced"]), 0.0, places=2)

    async def test_partial_delivery_reads_partially_delivered(self):
        _, line = await self._line()
        await line.update(qty_delivered=4)
        summary = await self._summary(line)
        self.assertEqual(summary["status"], "Partially Delivered")
        self.assertEqual(summary["color"], "orange")
        rows = summary_rows(summary)
        self.assertAlmostEqual(float(rows["Delivered"]), 4.0, places=2)
        self.assertAlmostEqual(float(rows["To deliver"]), 6.0, places=2)
        # Delivered-policy line: what shipped is what's billable.
        self.assertAlmostEqual(float(rows["To invoice"]), 4.0, places=2)

    async def test_full_delivery_without_invoice_stays_uninvoiced(self):
        """Fully shipped but unbilled is NOT the finished (green) state."""
        _, line = await self._line()
        await line.update(qty_delivered=10)
        summary = await self._summary(line)
        self.assertEqual(summary["status"], "Delivered")
        self.assertNotEqual(summary["color"], "green")
        # The invoicing half of the popover is introduced by a divider row.
        dividers = [row for row in summary["rows"] if row.get("divider")]
        self.assertEqual([row["label"] for row in dividers], ["Not Invoiced"])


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
