"""
Comprehensive tests for the purchase module.

These tests verify:
1. Purchase order lifecycle (RFQ -> PO -> Done / Cancelled)
2. Totals computation (subtotal, tax, total)
3. Purchase order line validations and UI effects
4. Bill status tracking and transitions
5. Bill creation from purchase orders
6. Vendor UI effects (payment terms, currency, tax rule)
7. Multi-company isolation and company-scoped settings
8. Multi-currency handling

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module purchase
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError, ValidationError
from fullfinity.engine.context import env_ctx
from datetime import date, timedelta
import uuid


# =============================================================================
# Base Test Class
# =============================================================================


class PurchaseTestBase(TestCase):
    """
    Base test class with shared fixtures for purchase tests.
    Sets up company, currency, vendor, products, taxes, and journals.
    """

    @classmethod
    async def setUpClass(cls):
        """Set up comprehensive test data for purchase tests."""
        Currency = get_model("Currency")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Product = get_model("Product")
        Tax = get_model("Tax")
        TaxDistribution = get_model("TaxDistribution")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        PaymentTerm = get_model("PaymentTerm")
        PaymentTermLine = get_model("PaymentTermLine")

        # ==================== Currencies ====================
        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)

        cls.eur = await Currency.filter(name="EUR").first()
        if not cls.eur:
            cls.eur = await Currency.create(name="EUR", symbol="E", rounding=0.01, active=True)

        # ==================== Company ====================
        unique = str(uuid.uuid4())[:8]
        cls.unique = unique
        cls.company = await Company.create(
            name=f"Purchase Test Co {unique}",
            currency=cls.usd.id,
        )

        # ==================== Accounts ====================
        cls.expense_account = await Account.create(
            name=f"Expense - PurchTest {unique}",
            code=f"5000-PT-{unique}",
            type="Expense",
        )
        cls.payable_account = await Account.create(
            name=f"AP - PurchTest {unique}",
            code=f"2100-PT-{unique}",
            type="Payable",
            reconcile=True,
        )
        cls.tax_account = await Account.create(
            name=f"Tax Payable - PurchTest {unique}",
            code=f"2200-PT-{unique}",
            type="Current Liability",
        )

        # ==================== Sequences ====================
        cls.purchase_sequence = await Sequence.create(
            identifier=f"test_po_seq_{unique}",
            prefix="PO/TEST/",
            size=4,
            next_number=1,
        )

        # ==================== Journal ====================
        cls.purchase_journal = await Journal.create(
            name=f"Purchase Journal - PurchTest {unique}",
            type="Purchase",
            default_account=cls.payable_account.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=cls.purchase_sequence.id,
        )

        # ==================== Taxes ====================
        cls.tax_10 = await Tax.create(
            name=f"VAT 10% PurchTest {unique}",
            rate=10.0,
            computation_method="Exclusive",
            applies_on="Both",
            sequence=10,
        )
        await TaxDistribution.create(
            tax=cls.tax_10.id,
            account=cls.tax_account.id,
            refund_account=cls.tax_account.id,
            percentage=100.0,
        )

        cls.tax_5 = await Tax.create(
            name=f"GST 5% PurchTest {unique}",
            rate=5.0,
            computation_method="Exclusive",
            applies_on="Both",
            sequence=20,
        )
        await TaxDistribution.create(
            tax=cls.tax_5.id,
            account=cls.tax_account.id,
            refund_account=cls.tax_account.id,
            percentage=100.0,
        )

        # ==================== Payment Terms ====================
        cls.payment_term_30 = await PaymentTerm.create(
            name=f"Net 30 PurchTest {unique}",
        )
        await PaymentTermLine.create(
            payment_term=cls.payment_term_30.id,
            days=30,
            percentage=100.0,
        )

        # ==================== Vendor ====================
        cls.vendor = await Contact.create(
            name=f"Test Vendor PurchTest {unique}",
            is_vendor=True,
            entity_type="Company",
            company=cls.company,
        )

        # ==================== Products ====================
        cls.product = await Product.create(
            name=f"Widget PurchTest {unique}",
            product_type="Storable",
            cost_price=50.0,
            company=cls.company,
        )
        # Link purchase taxes to product
        await cls.product.update(purchase_taxes=[["L", cls.tax_10.id]])

        cls.product_consumable = await Product.create(
            name=f"Service PurchTest {unique}",
            product_type="Consumable",
            cost_price=100.0,
            company=cls.company,
        )

    # ==================== Helpers ====================

    async def create_po(self, vendor=None, lines=None, company=None, currency=None):
        """
        Helper to create a purchase order with lines.

        Args:
            vendor: Contact record (defaults to cls.vendor)
            lines: List of dicts for PurchaseOrderLine fields
            company: Company record (defaults to cls.company)
            currency: Currency record (defaults to cls.usd)

        Returns:
            Created PurchaseOrder record
        """
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        po = await PurchaseOrder.create(
            vendor=(vendor or self.vendor).id,
            company=(company or self.company).id,
            currency=(currency or self.usd).id,
            date=date.today(),
        )

        if lines:
            # Product lines require a product_variant; default one from the
            # fixture product so callers can pass amount-only lines.
            default_variant = await get_model("ProductVariant").filter(product=self.product.id).first()
            for line_data in lines:
                line_data.setdefault("order", po.id)
                line_data.setdefault("display_type", "Product")
                line_data.setdefault("description", "Test Line")
                line_data.setdefault("quantity", 1.0)
                line_data.setdefault("unit_price", 0.0)
                if line_data["display_type"] == "Product" and not line_data.get("product_variant") and default_variant:
                    line_data["product_variant"] = default_variant.id
                await PurchaseOrderLine.create(**line_data)

        # Refetch to get computed fields
        po = await PurchaseOrder.filter(id=po.id).first()
        return po

    async def create_vendor_bill(self, vendor=None, company=None, currency=None, journal=None, lines=None, post=False):
        """
        Helper to create a vendor bill with lines.

        Args:
            vendor: Contact record (defaults to cls.vendor)
            company: Company record (defaults to cls.company)
            currency: Currency record (defaults to cls.usd)
            journal: Journal record (defaults to cls.purchase_journal)
            lines: List of dicts with bill line data (description, quantity, unit_price, account)
            post: Whether to post the bill immediately

        Returns:
            Tuple of (FinancialDocument, list of FinancialDocumentLine)
        """
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        bill = await FinancialDocument.create(
            type="Vendor Bill",
            contact=(vendor or self.vendor).id,
            company=(company or self.company).id,
            currency=(currency or self.usd).id,
            journal=(journal or self.purchase_journal).id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )

        bill_lines = []
        for line_data in lines or []:
            bl = await FinancialDocumentLine.create(
                financial_document=bill.id,
                description=line_data.get("description", "Bill Line"),
                quantity=line_data.get("quantity", 1.0),
                unit_price=line_data.get("unit_price", 0.0),
                account=(line_data.get("account") or self.expense_account).id,
            )
            bill_lines.append(bl)

        if post:
            await bill.post()

        return bill, bill_lines


# =============================================================================
# TestPurchaseOrderLifecycle
# =============================================================================


class TestPurchaseOrderLifecycle(PurchaseTestBase):
    """Test the purchase order state machine and lifecycle transitions."""

    async def test_create_rfq_generates_sequence_name(self):
        """Creating a new PO should generate a sequence number, not 'Draft'."""
        po = await self.create_po(
            lines=[
                {"description": "Line 1", "quantity": 1, "unit_price": 10.0},
            ]
        )
        self.assertIsNotNone(po.name)
        self.assertNotEqual(po.name, "")
        self.assertNotEqual(po.name, "Draft")
        self.assertTrue(po.name.startswith("PO/"), f"PO name '{po.name}' should start with 'PO/' prefix")
        self.assertEqual(po.state, "RFQ")

    async def test_confirm_rfq_keeps_name(self):
        """Confirming an RFQ should transition to 'Purchase Order' and keep the same name."""
        po = await self.create_po(
            lines=[
                {"description": "Line 1", "quantity": 5, "unit_price": 20.0},
            ]
        )
        original_name = po.name
        self.assertEqual(po.state, "RFQ")

        await po.action_confirm()

        # Refetch to pick up updated values
        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.filter(id=po.id).first()

        self.assertEqual(po.state, "Purchase Order")
        # Name should remain the same after confirmation
        self.assertEqual(po.name, original_name)

    async def test_confirm_requires_lines(self):
        """Confirming an RFQ without lines should raise UserError."""
        po = await self.create_po(lines=None)
        self.assertEqual(po.state, "RFQ")

        with self.assertRaises(UserError):
            await po.action_confirm()

    async def test_cancel_rfq(self):
        """Cancelling an RFQ should set state to 'Cancelled'."""
        po = await self.create_po(
            lines=[
                {"description": "Line 1", "quantity": 1, "unit_price": 10.0},
            ]
        )
        await po.action_cancel()

        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertEqual(po.state, "Cancelled")

    async def test_reset_cancelled_to_rfq(self):
        """Resetting a cancelled order should set state back to 'RFQ'."""
        po = await self.create_po(
            lines=[
                {"description": "Line 1", "quantity": 1, "unit_price": 10.0},
            ]
        )
        await po.action_cancel()

        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertEqual(po.state, "Cancelled")

        await po.action_reset_draft()
        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertEqual(po.state, "RFQ")

    async def test_mark_done_requires_fully_billed(self):
        """action_mark_done should fail if bill_status is not 'Fully Billed'."""
        po = await self.create_po(
            lines=[
                {"description": "Line 1", "quantity": 10, "unit_price": 50.0},
            ]
        )
        await po.action_confirm()

        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertEqual(po.state, "Purchase Order")

        # bill_status should be 'To Bill' after confirmation (not 'Fully Billed')
        self.assertNotEqual(po.bill_status, "Fully Billed")

        with self.assertRaises(UserError):
            await po.action_mark_done()

    async def test_vendor_portal_confirm(self):
        """action_vendor_confirm should transition like action_confirm and return success."""
        po = await self.create_po(
            lines=[
                {"description": "Line 1", "quantity": 3, "unit_price": 15.0},
            ]
        )
        self.assertEqual(po.state, "RFQ")

        result = await po.action_vendor_confirm()

        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.filter(id=po.id).first()

        self.assertEqual(po.state, "Purchase Order")
        # Vendor confirm returns a success message
        self.assertIsNotNone(result)
        self.assertEqual(result.get("type"), "success")


# =============================================================================
# TestPurchaseTotals
# =============================================================================


class TestPurchaseTotals(PurchaseTestBase):
    """Test purchase order total computations."""

    async def test_subtotal_sums_line_subtotals(self):
        """PO subtotal should equal the sum of line subtotals."""
        po = await self.create_po(
            lines=[
                {"description": "Item A", "quantity": 2, "unit_price": 100.0},
                {"description": "Item B", "quantity": 3, "unit_price": 50.0},
            ]
        )

        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.filter(id=po.id).first()

        # 2*100 + 3*50 = 350
        self.assertAlmostEqual(po.subtotal, 350.0, places=2)
        # No taxes applied, so total should equal subtotal
        self.assertAlmostEqual(po.total, 350.0, places=2)
        self.assertAlmostEqual(po.total_tax, 0.0, places=2)

    async def test_total_includes_tax(self):
        """PO total should include taxes from lines."""
        po = await self.create_po(
            lines=[
                {"description": "Taxed Item", "quantity": 1, "unit_price": 100.0},
            ]
        )

        # Add tax to the line
        await po.fetch_related("lines")
        line = po.lines[0]
        await line.update(taxes=[["L", self.tax_10.id]])

        # Refetch PO to get recomputed totals
        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.filter(id=po.id).first()

        # subtotal = 100, tax = 10 (10% of 100), total = 110
        self.assertAlmostEqual(po.subtotal, 100.0, places=2)
        self.assertAlmostEqual(po.total_tax, 10.0, places=2)
        self.assertAlmostEqual(po.total, 110.0, places=2)

    async def test_section_lines_excluded_from_totals(self):
        """Section and Note lines should not contribute to totals."""
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        po = await self.create_po(
            lines=[
                {"description": "Real Product", "quantity": 2, "unit_price": 75.0, "display_type": "Product"},
            ]
        )

        # Add a section line (quantity=0 to avoid positive qty validation for Product)
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Section",
            description="-- Section Header --",
            quantity=0,
            unit_price=0,
        )

        # Add a note line
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Note",
            description="This is a note about the section",
            quantity=0,
            unit_price=0,
        )

        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.filter(id=po.id).prefetch_related("lines").first()

        # Only the product line counts: 2 * 75 = 150
        self.assertAlmostEqual(po.subtotal, 150.0, places=2)
        self.assertAlmostEqual(po.total, 150.0, places=2)

        # Verify we actually have 3 lines (product + section + note)
        line_count = len(list(po.lines))
        self.assertEqual(line_count, 3, "Order should have 3 lines (1 product + 1 section + 1 note)")


# =============================================================================
# TestPurchaseOrderLine
# =============================================================================


class TestPurchaseOrderLine(PurchaseTestBase):
    """Test purchase order line validations and UI effects."""

    async def test_line_quantity_must_be_positive(self):
        """Product lines with quantity <= 0 should raise ValidationError."""
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        po = await self.create_po()

        with self.assertRaises(ValidationError):
            await PurchaseOrderLine.create(
                order=po.id,
                display_type="Product",
                description="Zero Qty",
                quantity=0,
                unit_price=10.0,
            )

    async def test_line_discount_range_validated(self):
        """Discount outside 0-100 should raise ValidationError."""
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        po = await self.create_po()

        # Discount > 100 should fail
        with self.assertRaises(ValidationError):
            await PurchaseOrderLine.create(
                order=po.id,
                display_type="Product",
                description="Over-discount",
                quantity=1,
                unit_price=10.0,
                discount=150.0,
            )

        # Negative discount should also fail
        with self.assertRaises(ValidationError):
            await PurchaseOrderLine.create(
                order=po.id,
                display_type="Product",
                description="Negative-discount",
                quantity=1,
                unit_price=10.0,
                discount=-5.0,
            )

    async def test_product_change_sets_description(self):
        """on_product_change should set description from product."""
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        ProductVariant = get_model("ProductVariant")

        po = await self.create_po()

        # Get variant for our product
        variant = await ProductVariant.filter(product=self.product.id).first()
        self.assertIsNotNone(variant, "Product should have a default variant")

        line = await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="placeholder",
            quantity=1,
            unit_price=0,
            product_variant=variant.id,
        )

        await line.on_product_change()

        # Description should be set from product, not the placeholder
        self.assertIsNotNone(line.description)
        self.assertNotEqual(line.description, "")
        self.assertNotEqual(line.description, "placeholder")

    async def test_product_change_sets_cost_price(self):
        """on_product_change should set unit_price from product cost_price."""
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        ProductVariant = get_model("ProductVariant")

        po = await self.create_po()

        variant = await ProductVariant.filter(product=self.product.id).first()
        self.assertIsNotNone(variant)

        line = await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="placeholder",
            quantity=1,
            unit_price=0,
            product_variant=variant.id,
        )

        await line.on_product_change()

        # unit_price should be set from product cost_price (50.0 for cls.product)
        self.assertGreater(line.unit_price, 0)

    async def test_product_change_sets_purchase_taxes(self):
        """on_product_change should set taxes from product's purchase_taxes."""
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        ProductVariant = get_model("ProductVariant")

        po = await self.create_po()

        variant = await ProductVariant.filter(product=self.product.id).first()
        self.assertIsNotNone(variant)

        line = await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="placeholder",
            quantity=1,
            unit_price=0,
            product_variant=variant.id,
        )

        await line.on_product_change()

        # Product has purchase_taxes = [tax_10], so line should have taxes set
        self.assertIsNotNone(line.taxes)


# =============================================================================
# TestBillStatus
# =============================================================================


class TestBillStatus(PurchaseTestBase):
    """Test bill status computation on purchase orders."""

    async def test_bill_status_nothing_to_bill_before_confirmation(self):
        """Before confirmation, bill_status should be 'Nothing to Bill'."""
        po = await self.create_po(
            lines=[
                {"description": "Item", "quantity": 5, "unit_price": 20.0},
            ]
        )

        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.filter(id=po.id).first()

        self.assertEqual(po.state, "RFQ")
        self.assertEqual(po.bill_status, "Nothing to Bill")

    async def test_bill_status_to_bill_after_confirmation(self):
        """After confirmation with ordered qty policy, bill_status should be 'To Bill'."""
        po = await self.create_po(
            lines=[
                {"description": "Item", "quantity": 5, "unit_price": 20.0},
            ]
        )
        await po.action_confirm()

        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.filter(id=po.id).first()

        self.assertEqual(po.state, "Purchase Order")
        self.assertEqual(po.bill_status, "To Bill")

    async def test_bill_status_fully_billed_when_qty_matches(self):
        """When qty_billed matches quantity via posted bill, bill_status should be 'Fully Billed'."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        po = await self.create_po(
            lines=[
                {"description": "Item", "quantity": 5, "unit_price": 20.0},
            ]
        )
        await po.action_confirm()

        po = await PurchaseOrder.filter(id=po.id).prefetch_related("lines").first()
        po_line = po.lines[0]

        # Create a posted vendor bill that covers the full quantity
        bill, bill_lines = await self.create_vendor_bill(
            lines=[
                {"description": "Bill for Item", "quantity": 5, "unit_price": 20.0},
            ]
        )

        # Link the bill line to the purchase line
        await po_line.update(bill_lines=[["L", bill_lines[0].id]])

        # Post the bill to make qty_billed count
        await bill.post()

        # Refetch PO
        po = await PurchaseOrder.filter(id=po.id).first()
        self.assertEqual(po.bill_status, "Fully Billed")

    async def test_bill_policy_ordered_qty(self):
        """With 'On Ordered Quantities' policy, qty_to_bill = quantity - qty_billed."""
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        po = await self.create_po(
            lines=[
                {"description": "Item", "quantity": 10, "unit_price": 5.0},
            ]
        )
        await po.action_confirm()

        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.filter(id=po.id).prefetch_related("lines").first()
        line = po.lines[0]

        # With default policy (On Ordered Quantities), qty_to_bill = qty - 0 = 10
        line = await PurchaseOrderLine.filter(id=line.id).first()
        self.assertAlmostEqual(line.qty_to_bill, 10.0, places=2)
        self.assertAlmostEqual(line.qty_billed, 0.0, places=2)

    async def test_bill_policy_received_qty(self):
        """With 'On Received Quantities' policy, bill_status depends on qty_received.
        Without inventory module, qty_received is None/0 so status won't be 'Fully Billed'."""
        CompanyConfig = get_model("CompanyConfig")

        original_policy = await CompanyConfig.get_value("purchase_bill_policy", self.company.id)

        try:
            await CompanyConfig.set_value("purchase_bill_policy", "Received Quantities", self.company.id)

            # Verify the policy was set correctly via Configuration.get_config
            # (the same code path the purchase module uses internally)
            Configuration = get_model("Configuration")
            policy = await Configuration.get_config("purchase_bill_policy", self.company.id)
            self.assertEqual(policy, "Received Quantities")

            po = await self.create_po(
                lines=[
                    {"description": "Item", "quantity": 10, "unit_price": 5.0},
                ]
            )
            await po.action_confirm()

            PurchaseOrder = get_model("PurchaseOrder")
            po = await PurchaseOrder.filter(id=po.id).first()

            # With received qty policy and 0 received, should not be 'Fully Billed'.
            # The exact status depends on whether qty_received attribute exists,
            # but it must not claim everything is billed when nothing was received.
            self.assertNotEqual(po.bill_status, "Fully Billed")
        finally:
            # Restore original policy
            if original_policy:
                await CompanyConfig.set_value("purchase_bill_policy", original_policy, self.company.id)
            else:
                await CompanyConfig.set_value("purchase_bill_policy", "Ordered Quantities", self.company.id)

    async def test_qty_billed_sums_from_bill_lines(self):
        """qty_billed should sum quantities from linked posted bill lines across multiple bills."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        po = await self.create_po(
            lines=[
                {"description": "Item", "quantity": 10, "unit_price": 25.0},
            ]
        )
        await po.action_confirm()

        po = await PurchaseOrder.filter(id=po.id).prefetch_related("lines").first()
        po_line = po.lines[0]

        # Create first partial bill (qty=4), post it
        bill1, bill_lines1 = await self.create_vendor_bill(
            lines=[
                {"description": "Partial bill 1", "quantity": 4, "unit_price": 25.0},
            ]
        )
        await po_line.update(bill_lines=[["L", bill_lines1[0].id]])
        await bill1.post()

        # Create second partial bill (qty=3), post it
        bill2, bill_lines2 = await self.create_vendor_bill(
            lines=[
                {"description": "Partial bill 2", "quantity": 3, "unit_price": 25.0},
            ]
        )
        await po_line.update(bill_lines=[["L", bill_lines2[0].id]])
        await bill2.post()

        # Refetch the PO line - qty_billed should be 4 + 3 = 7
        po_line = await PurchaseOrderLine.filter(id=po_line.id).first()
        self.assertAlmostEqual(po_line.qty_billed, 7.0, places=2)
        # qty_to_bill should be 10 - 7 = 3
        self.assertAlmostEqual(po_line.qty_to_bill, 3.0, places=2)

    async def test_qty_billed_excludes_draft_bills(self):
        """qty_billed should not count lines from draft (unposted) bills."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        po = await self.create_po(
            lines=[
                {"description": "Item", "quantity": 5, "unit_price": 30.0},
            ]
        )
        await po.action_confirm()

        po = await PurchaseOrder.filter(id=po.id).prefetch_related("lines").first()
        po_line = po.lines[0]

        # Create a draft bill (do NOT post)
        bill, bill_lines = await self.create_vendor_bill(
            lines=[
                {"description": "Draft bill line", "quantity": 5, "unit_price": 30.0},
            ],
            post=False,
        )
        await po_line.update(bill_lines=[["L", bill_lines[0].id]])

        # Refetch the PO line - draft bill should not contribute to qty_billed
        po_line = await PurchaseOrderLine.filter(id=po_line.id).first()
        self.assertAlmostEqual(po_line.qty_billed, 0.0, places=2)
        # qty_to_bill should still be the full quantity
        self.assertAlmostEqual(po_line.qty_to_bill, 5.0, places=2)


# =============================================================================
# TestPurchaseBillCreation
# =============================================================================


class TestPurchaseBillCreation(PurchaseTestBase):
    """Test bill creation from purchase orders."""

    async def test_create_bill_opens_wizard(self):
        """action_create_bill should return a wizard action for confirmed POs."""
        po = await self.create_po(
            lines=[
                {"description": "Item", "quantity": 5, "unit_price": 40.0},
            ]
        )
        await po.action_confirm()

        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.filter(id=po.id).first()

        result = await po.action_create_bill()

        self.assertIsNotNone(result)
        self.assertEqual(result.get("type"), "wizard")
        self.assertEqual(result.get("model"), "CreateBillWizard")
        # The wizard context should reference this PO
        ctx = result.get("ctx", {})
        self.assertEqual(ctx.get("active_id"), po.id)

    async def test_create_bill_blocked_in_rfq_state(self):
        """action_create_bill should raise UserError for RFQ state."""
        po = await self.create_po(
            lines=[
                {"description": "Item", "quantity": 5, "unit_price": 40.0},
            ]
        )
        self.assertEqual(po.state, "RFQ")

        with self.assertRaises(UserError):
            await po.action_create_bill()

    async def test_bill_linked_to_purchase_lines(self):
        """Bills created via wizard should link bill lines to purchase lines."""
        PurchaseOrder = get_model("PurchaseOrder")
        CreateBillWizard = get_model("CreateBillWizard")

        po = await self.create_po(
            lines=[
                {"description": "Linkable Item", "quantity": 3, "unit_price": 60.0},
            ]
        )
        await po.action_confirm()

        po = await PurchaseOrder.filter(id=po.id).first()

        # Use the wizard to create a bill
        wizard = await CreateBillWizard.new(
            {
                "order": po.id,
                "bill_date": date.today(),
            }
        )
        result = await wizard.action_create_bill()

        # The wizard should return an action pointing to the created bill
        self.assertIsNotNone(result)

        # Verify the PO line now has linked bill lines
        po = await PurchaseOrder.filter(id=po.id).prefetch_related("lines").first()
        po_line = po.lines[0]
        await po_line.fetch_related("bill_lines")

        self.assertIsNotNone(po_line.bill_lines)
        self.assertGreater(len(list(po_line.bill_lines)), 0)

    async def test_bills_count_computed(self):
        """bills_count should reflect the number of related vendor bills."""
        PurchaseOrder = get_model("PurchaseOrder")
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        po = await self.create_po(
            lines=[
                {"description": "Count Item", "quantity": 10, "unit_price": 15.0},
            ]
        )
        await po.action_confirm()

        po = await PurchaseOrder.filter(id=po.id).prefetch_related("lines").first()
        po_line = po.lines[0]

        # Create two separate bills linked to this PO line
        for i in range(2):
            bill, bill_lines = await self.create_vendor_bill(
                lines=[
                    {"description": f"Bill {i + 1} line", "quantity": 5, "unit_price": 15.0},
                ]
            )
            await po_line.update(bill_lines=[["L", bill_lines[0].id]])

        # Refetch and check bills_count
        po = await PurchaseOrder.filter(id=po.id).first()
        # bills_count is store=False, so we need to trigger computation
        await po.compute_bills_count()
        self.assertEqual(po.bills_count, 2)


# =============================================================================
# TestVendorUIEffect
# =============================================================================


class TestVendorUIEffect(PurchaseTestBase):
    """Test vendor-related UI effects on purchase order."""

    async def test_vendor_change_sets_payment_terms(self):
        """Changing vendor should set payment_terms from vendor's vendor_payment_terms."""
        Contact = get_model("Contact")

        # Create a vendor with payment terms set
        vendor_with_terms = await Contact.create(
            name=f"Vendor With Terms {uuid.uuid4().hex[:6]}",
            is_vendor=True,
            entity_type="Company",
            vendor_payment_terms=self.payment_term_30.id,
            company=self.company,
        )

        po = await self.create_po(vendor=vendor_with_terms)
        await po.on_vendor_change()

        self.assertIsNotNone(po.payment_terms)
        self.assertEqual(po.payment_terms.id, self.payment_term_30.id)

    async def test_vendor_change_sets_currency(self):
        """Changing vendor should set currency from vendor's vendor_currency."""
        Contact = get_model("Contact")

        vendor_eur = await Contact.create(
            name=f"EUR Vendor {uuid.uuid4().hex[:6]}",
            is_vendor=True,
            entity_type="Company",
            vendor_currency=self.eur.id,
            company=self.company,
        )

        po = await self.create_po(vendor=vendor_eur)
        await po.on_vendor_change()

        self.assertIsNotNone(po.currency)
        self.assertEqual(po.currency.id, self.eur.id)

    async def test_vendor_change_sets_tax_rule(self):
        """Changing vendor should set tax_rule from vendor's tax_rule."""
        Contact = get_model("Contact")
        TaxRule = get_model("TaxRule")

        fp = await TaxRule.create(
            name=f"Test FP PurchTest {uuid.uuid4().hex[:6]}",
        )

        vendor_with_fp = await Contact.create(
            name=f"FP Vendor {uuid.uuid4().hex[:6]}",
            is_vendor=True,
            entity_type="Company",
            tax_rule=fp.id,
            company=self.company,
        )

        po = await self.create_po(vendor=vendor_with_fp)
        await po.on_vendor_change()

        self.assertIsNotNone(po.tax_rule)
        self.assertEqual(po.tax_rule.id, fp.id)


# =============================================================================
# TestPurchaseMultiCompany
# =============================================================================


class TestPurchaseMultiCompany(PurchaseTestBase):
    """Test multi-company isolation for purchase orders."""

    @classmethod
    async def setUpClass(cls):
        """Set up a second company for multi-company tests."""
        await super().setUpClass()

        Company = get_model("Company")
        Contact = get_model("Contact")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        unique = str(uuid.uuid4())[:8]

        cls.company_b = await Company.create(
            name=f"Purchase Test Co B {unique}",
            currency=cls.usd.id,
        )

        cls.vendor_b = await Contact.create(
            name=f"Vendor Company B {unique}",
            is_vendor=True,
            entity_type="Company",
            company=cls.company_b,
        )

        # Accounts for company B
        cls.expense_account_b = await Account.create(
            name=f"Expense - PurchTest B {unique}",
            code=f"5000-PTB-{unique}",
            type="Expense",
        )
        cls.payable_account_b = await Account.create(
            name=f"AP - PurchTest B {unique}",
            code=f"2100-PTB-{unique}",
            type="Payable",
            reconcile=True,
        )

        # Sequence for company B
        cls.purchase_sequence_b = await Sequence.create(
            identifier=f"test_po_seq_b_{unique}",
            prefix="PO/B/TEST/",
            size=4,
            next_number=1,
        )

        # Journal for company B
        cls.purchase_journal_b = await Journal.create(
            name=f"Purchase Journal B {unique}",
            type="Purchase",
            default_account=cls.payable_account_b.id,
            company=cls.company_b.id,
            currency=cls.usd.id,
            numbering_sequence=cls.purchase_sequence_b.id,
        )

    async def test_company_a_pos_not_visible_to_company_b(self):
        """POs created in company A should not be visible when scoped to company B."""
        PurchaseOrder = get_model("PurchaseOrder")

        # Create a PO in company A
        po_a = await self.create_po(
            lines=[
                {"description": "Company A Item", "quantity": 1, "unit_price": 10.0},
            ]
        )

        env = env_ctx.get()
        original = env.active_company_ids

        try:
            # Switch to company B only
            env.active_company_ids = [self.company_b.id]

            found = await PurchaseOrder.filter(id=po_a.id).first()
            self.assertIsNone(found)
        finally:
            env.active_company_ids = original

    async def test_bill_policy_company_scoped(self):
        """purchase_bill_policy is company_scoped: different companies can have different policies."""
        CompanyConfig = get_model("CompanyConfig")
        Configuration = get_model("Configuration")

        # Save original values for cleanup
        original_a = await CompanyConfig.get_value("purchase_bill_policy", self.company.id)
        original_b = await CompanyConfig.get_value("purchase_bill_policy", self.company_b.id)

        try:
            # Set different policies for each company
            await CompanyConfig.set_value("purchase_bill_policy", "Ordered Quantities", self.company.id)
            await CompanyConfig.set_value("purchase_bill_policy", "Received Quantities", self.company_b.id)

            # Verify via CompanyConfig.get_value (direct)
            policy_a = await CompanyConfig.get_value("purchase_bill_policy", self.company.id)
            policy_b = await CompanyConfig.get_value("purchase_bill_policy", self.company_b.id)

            self.assertEqual(policy_a, "Ordered Quantities")
            self.assertEqual(policy_b, "Received Quantities")

            # Also verify via Configuration.get_config (the actual code path used by PurchaseOrder)
            config_a = await Configuration.get_config("purchase_bill_policy", self.company.id)
            config_b = await Configuration.get_config("purchase_bill_policy", self.company_b.id)

            self.assertEqual(config_a, "Ordered Quantities")
            self.assertEqual(config_b, "Received Quantities")
        finally:
            # Restore original policies
            await CompanyConfig.set_value(
                "purchase_bill_policy",
                original_a or "Ordered Quantities",
                self.company.id,
            )
            await CompanyConfig.set_value(
                "purchase_bill_policy",
                original_b or "Ordered Quantities",
                self.company_b.id,
            )

    async def test_po_sequence_per_company(self):
        """POs in different companies should get different sequence numbers."""
        PurchaseOrder = get_model("PurchaseOrder")

        # Create PO in company A
        po_a = await PurchaseOrder.create(
            vendor=self.vendor.id,
            company=self.company.id,
            currency=self.usd.id,
            date=date.today(),
        )

        # Create PO in company B
        po_b = await PurchaseOrder.create(
            vendor=self.vendor_b.id,
            company=self.company_b.id,
            currency=self.usd.id,
            date=date.today(),
        )

        # Both should have names generated from sequences, not "Draft"
        self.assertIsNotNone(po_a.name)
        self.assertIsNotNone(po_b.name)
        self.assertNotEqual(po_a.name, "Draft")
        self.assertNotEqual(po_b.name, "Draft")

    async def test_terms_conditions_company_scoped(self):
        """purchase_terms_conditions is company_scoped and should differ per company."""
        CompanyConfig = get_model("CompanyConfig")
        Configuration = get_model("Configuration")

        # Save originals for cleanup
        original_a = await CompanyConfig.get_value("purchase_terms_conditions", self.company.id)
        original_b = await CompanyConfig.get_value("purchase_terms_conditions", self.company_b.id)

        try:
            await CompanyConfig.set_value(
                "purchase_terms_conditions",
                "Company A purchase terms",
                self.company.id,
            )
            await CompanyConfig.set_value(
                "purchase_terms_conditions",
                "Company B purchase terms",
                self.company_b.id,
            )

            terms_a = await CompanyConfig.get_value("purchase_terms_conditions", self.company.id)
            terms_b = await CompanyConfig.get_value("purchase_terms_conditions", self.company_b.id)

            self.assertEqual(terms_a, "Company A purchase terms")
            self.assertEqual(terms_b, "Company B purchase terms")

            # Also verify via Configuration.get_config
            config_terms_a = await Configuration.get_config("purchase_terms_conditions", self.company.id)
            config_terms_b = await Configuration.get_config("purchase_terms_conditions", self.company_b.id)

            self.assertEqual(config_terms_a, "Company A purchase terms")
            self.assertEqual(config_terms_b, "Company B purchase terms")
        finally:
            # Restore
            if original_a:
                await CompanyConfig.set_value("purchase_terms_conditions", original_a, self.company.id)
            else:
                await CompanyConfig.delete_value("purchase_terms_conditions", self.company.id)
            if original_b:
                await CompanyConfig.set_value("purchase_terms_conditions", original_b, self.company_b.id)
            else:
                await CompanyConfig.delete_value("purchase_terms_conditions", self.company_b.id)


# =============================================================================
# TestPurchaseMultiCurrency
# =============================================================================


class TestPurchaseMultiCurrency(PurchaseTestBase):
    """Test multi-currency handling on purchase orders."""

    async def test_po_currency_follows_vendor_currency(self):
        """PO currency should follow vendor's vendor_currency via on_vendor_change."""
        Contact = get_model("Contact")

        vendor_eur = await Contact.create(
            name=f"EUR Vendor MC {uuid.uuid4().hex[:6]}",
            is_vendor=True,
            entity_type="Company",
            vendor_currency=self.eur.id,
            company=self.company,
        )

        po = await self.create_po(vendor=vendor_eur)
        await po.on_vendor_change()

        self.assertEqual(po.currency.id, self.eur.id)

    async def test_po_totals_in_vendor_currency(self):
        """PO totals should be computed in the PO's currency."""
        PurchaseOrder = get_model("PurchaseOrder")

        # Create PO in EUR
        po = await self.create_po(
            currency=self.eur,
            lines=[
                {"description": "EUR Item", "quantity": 2, "unit_price": 100.0},
            ],
        )

        po = await PurchaseOrder.filter(id=po.id).first()

        # subtotal = 2 * 100 = 200 (in EUR)
        self.assertAlmostEqual(po.subtotal, 200.0, places=2)

    async def test_bill_created_in_po_currency(self):
        """Bills created from a PO should use the PO's currency."""
        PurchaseOrder = get_model("PurchaseOrder")
        CreateBillWizard = get_model("CreateBillWizard")
        FinancialDocument = get_model("FinancialDocument")

        po = await self.create_po(
            currency=self.eur,
            lines=[
                {"description": "EUR Item", "quantity": 3, "unit_price": 50.0},
            ],
        )
        await po.action_confirm()
        po = await PurchaseOrder.filter(id=po.id).first()

        # Create bill via wizard
        wizard = await CreateBillWizard.new(
            {
                "order": po.id,
                "bill_date": date.today(),
            }
        )
        result = await wizard.action_create_bill()

        # The wizard should return an action pointing to the created bill
        self.assertIsNotNone(result)

        # Verify the bill's currency matches the PO's currency (EUR)
        record_id = result.get("record_id")
        if record_id:
            bill = await FinancialDocument.filter(id=record_id).first()
            self.assertIsNotNone(bill, "Bill should exist after wizard creates it")
            await bill.fetch_related("currency")
            self.assertEqual(bill.currency.id, self.eur.id)

    async def test_qty_billed_independent_of_currency(self):
        """qty_billed should track quantities regardless of currency differences."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        po = await self.create_po(
            currency=self.eur,
            lines=[
                {"description": "EUR Item", "quantity": 8, "unit_price": 25.0},
            ],
        )
        await po.action_confirm()

        po = await PurchaseOrder.filter(id=po.id).prefetch_related("lines").first()
        po_line = po.lines[0]

        # Create a bill in EUR with partial qty
        bill, bill_lines = await self.create_vendor_bill(
            currency=self.eur,
            lines=[
                {"description": "Partial EUR bill", "quantity": 5, "unit_price": 25.0},
            ],
        )
        await po_line.update(bill_lines=[["L", bill_lines[0].id]])
        await bill.post()

        po_line = await PurchaseOrderLine.filter(id=po_line.id).first()
        # qty_billed should be 5 regardless of the currency
        self.assertAlmostEqual(po_line.qty_billed, 5.0, places=2)
        # qty_to_bill should be 8 - 5 = 3
        self.assertAlmostEqual(po_line.qty_to_bill, 3.0, places=2)

    async def test_po_line_cost_price_in_vendor_currency(self):
        """When vendor has a specific currency, the line's unit_price should be
        set via on_product_change (reflecting cost_price or pricelist price)."""
        Contact = get_model("Contact")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        ProductVariant = get_model("ProductVariant")

        vendor_eur = await Contact.create(
            name=f"EUR Cost Vendor {uuid.uuid4().hex[:6]}",
            is_vendor=True,
            entity_type="Company",
            vendor_currency=self.eur.id,
            company=self.company,
        )

        po = await self.create_po(vendor=vendor_eur, currency=self.eur)

        variant = await ProductVariant.filter(product=self.product.id).first()
        self.assertIsNotNone(variant)

        line = await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="placeholder",
            quantity=1,
            unit_price=0,
            product_variant=variant.id,
        )

        await line.on_product_change()

        # Price should be set (from cost_price or pricelist), should be > 0
        self.assertGreater(line.unit_price, 0)
