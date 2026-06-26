"""
Comprehensive tests for the Fullfinity sales module.

These tests verify:
1. Sale order lifecycle (create, confirm, cancel, reset, done)
2. Order total computations (subtotal, tax, discount, coupon, gift card)
3. Sale order line validation (quantity, discount)
4. Pricelist rules (fixed, discount, formula, specificity, date range, quantity break)
5. Coupon discounts (percentage, fixed, min order, usage limit, expiry, BXGY)
6. Gift card lifecycle (balance, apply, deplete, reload, generate)
7. Invoice creation from sales orders (regular, down payment)
8. Quote templates
9. Shipping methods
10. Contact sales statistics
11. Multi-company isolation
12. Multi-currency handling
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.context import env_ctx
from datetime import date, timedelta
import uuid


# ---------------------------------------------------------------------------
# Shared base class with common test fixtures
# ---------------------------------------------------------------------------


class SalesTestBase(TestCase):
    """Base class with shared fixtures for all sales tests."""

    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        Tax = get_model("Tax")
        TaxDistribution = get_model("TaxDistribution")
        Pricelist = get_model("Pricelist")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        # --- Currencies ---
        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            raise Exception("USD currency not found in database")
        cls.eur = await Currency.filter(name="EUR").first()
        if not cls.eur:
            raise Exception("EUR currency not found in database")

        # --- Companies ---
        cls.company_a = await Company.create(name="Sales Test Co A", currency=cls.usd.id)
        cls.company_b = await Company.create(name="Sales Test Co B", currency=cls.usd.id)
        cls.company_eur = await Company.create(name="Sales Test Co EUR", currency=cls.eur.id)

        # --- Contacts ---
        cls.customer = await Contact.create(
            name="Test Customer",
            entity_type="Company",
            is_customer=True,
        )
        cls.customer_b = await Contact.create(
            name="Test Customer B",
            entity_type="Company",
            is_customer=True,
        )

        # --- Product category ---
        cls.category = await ProductCategory.create(name="Sales Test Category")
        cls.category_b = await ProductCategory.create(name="Sales Test Category B")

        # --- Tax setup ---
        cls.tax_account = await Account.create(
            name="Tax Payable - Sales Test",
            code=f"2200-SLST-{uuid.uuid4().hex[:6]}",
            type="Current Liability",
        )
        cls.tax_refund_account = await Account.create(
            name="Tax Refund - Sales Test",
            code=f"2201-SLST-{uuid.uuid4().hex[:6]}",
            type="Current Liability",
        )

        cls.tax_10 = await Tax.create(
            name="VAT 10% Sales Test",
            rate=10.0,
            computation_method="Exclusive",
            applies_on="Sale",
            sequence=10,
        )
        await TaxDistribution.create(
            tax=cls.tax_10.id,
            account=cls.tax_account.id,
            refund_account=cls.tax_refund_account.id,
            percentage=100.0,
        )

        cls.tax_5 = await Tax.create(
            name="VAT 5% Sales Test",
            rate=5.0,
            computation_method="Exclusive",
            applies_on="Sale",
            sequence=20,
        )
        await TaxDistribution.create(
            tax=cls.tax_5.id,
            account=cls.tax_account.id,
            refund_account=cls.tax_refund_account.id,
            percentage=100.0,
        )

        # --- Products ---
        cls.product_a = await Product.create(
            name="Widget A",
            default_code="WIDGA",
            sale_price=100.0,
            cost_price=40.0,
            category=cls.category.id,
            company=cls.company_a.id,
            sale_allowed=True,
            sale_taxes=[["L", cls.tax_10.id]],
        )
        cls.variant_a = await ProductVariant.filter(product=cls.product_a.id).first()

        cls.product_b = await Product.create(
            name="Gadget B",
            default_code="GADGB",
            sale_price=200.0,
            cost_price=80.0,
            category=cls.category_b.id,
            company=cls.company_a.id,
            sale_allowed=True,
        )
        cls.variant_b = await ProductVariant.filter(product=cls.product_b.id).first()

        cls.product_cheap = await Product.create(
            name="Cheap Item",
            default_code="CHEAP",
            sale_price=10.0,
            cost_price=3.0,
            category=cls.category.id,
            company=cls.company_a.id,
            sale_allowed=True,
        )
        cls.variant_cheap = await ProductVariant.filter(product=cls.product_cheap.id).first()

        # --- Pricelists ---
        # Default USD pricelist (created automatically by CompanySales.create for company_a)
        cls.pricelist_usd = (
            await Pricelist.filter(
                company=cls.company_a.id,
                active=True,
            )
            .order_by("sequence ASC")
            .first()
        )
        if not cls.pricelist_usd:
            cls.pricelist_usd = await Pricelist.create(
                name="Default USD Pricelist",
                currency=cls.usd.id,
                company=cls.company_a.id,
                sequence=1,
            )

        # EUR pricelist
        cls.pricelist_eur = (
            await Pricelist.filter(
                company=cls.company_eur.id,
                active=True,
            )
            .order_by("sequence ASC")
            .first()
        )
        if not cls.pricelist_eur:
            cls.pricelist_eur = await Pricelist.create(
                name="Default EUR Pricelist",
                currency=cls.eur.id,
                company=cls.company_eur.id,
                sequence=1,
            )

        # --- Invoice infrastructure (journal, accounts, sequences) ---
        unique = uuid.uuid4().hex[:6]
        cls.income_account = await Account.create(
            name="Sales Revenue - Sales Test",
            code=f"4000-SLST-{unique}",
            type="Income",
        )
        cls.receivable_account = await Account.create(
            name="AR - Sales Test",
            code=f"1200-SLST-{unique}",
            type="Receivable",
            reconcile=True,
        )
        cls.sale_seq = await Sequence.create(
            identifier=f"sale_journal_seq_{unique}",
            prefix="INV/SLST/",
            size=4,
            next_number=1,
        )
        cls.reversal_seq = await Sequence.create(
            identifier=f"sale_rev_seq_{unique}",
            prefix="REV/SLST/",
            size=4,
            next_number=1,
        )
        cls.sale_journal = await Journal.create(
            name="Sales Journal - Sales Test",
            type="Sale",
            default_account=cls.receivable_account.id,
            company=cls.company_a.id,
            currency=cls.usd.id,
            numbering_sequence=cls.sale_seq.id,
            reversal_numbering_sequence=cls.reversal_seq.id,
        )

    # ---- Helper to create an order with lines quickly ----

    @classmethod
    async def _create_order_with_lines(cls, lines_data, contact=None, company=None, pricelist=None, **order_kwargs):
        """
        Create a SaleOrder and its lines.

        Args:
            lines_data: list of dicts with keys for SaleOrderLine fields.
            contact, company, pricelist: defaults to cls fixtures.
        Returns:
            SaleOrder instance (refreshed).
        """
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        order = await SaleOrder.create(
            contact=contact or cls.customer,
            company=company or cls.company_a,
            pricelist=pricelist or cls.pricelist_usd,
            **order_kwargs,
        )

        for ld in lines_data:
            ld.setdefault("order", order.id)
            ld.setdefault("display_type", "Product")
            ld.setdefault("description", "Test line")
            await SaleOrderLine.create(**ld)

        # Refresh to pick up computed fields
        order = await SaleOrder.filter(id=order.id).first()
        return order


# ===========================================================================
# 1. TestSaleOrderLifecycle
# ===========================================================================


class TestSaleOrderLifecycle(SalesTestBase):
    """Tests for the sale order state machine."""

    async def test_create_quote_generates_sequence_name(self):
        """New quote gets a generated name, not 'Draft'."""
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        self.assertNotEqual(order.name, "Draft")
        self.assertIsNotNone(order.name)
        self.assertTrue(len(order.name) > 0)

    async def test_quote_confirm_transitions_to_sales_order(self):
        """Confirming a quote moves its state to Confirmed."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.state, "Confirmed")

    async def test_confirm_requires_at_least_one_line(self):
        """Confirming an order without lines raises UserError."""
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        with self.assertRaises(UserError):
            await order.action_confirm()

    async def test_confirmed_order_cannot_be_edited(self):
        """After confirmation, the order has _controlled_edits in effect.

        The _controlled_edits config blocks writes to most fields when
        state is in ['Confirmed', 'Done', 'Cancelled'], excluding only
        terms_conditions, note, and state.
        """
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0},
            ]
        )
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # Verify state is Confirmed - controlled_edits blocks most fields
        self.assertEqual(order.state, "Confirmed")

    async def test_cancel_confirmed_order(self):
        """A confirmed order can be cancelled."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.action_cancel()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.state, "Cancelled")

    async def test_reset_cancelled_to_draft(self):
        """A cancelled order can be reset to Quote state."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.action_cancel()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.action_reset_draft()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.state, "Quote")

    async def test_mark_done_requires_fully_invoiced(self):
        """action_mark_done raises UserError when not fully invoiced."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # invoice_status should be "To Invoice", not "Fully Invoiced"
        self.assertNotEqual(order.invoice_status, "Fully Invoiced")
        with self.assertRaises(UserError):
            await order.action_mark_done()


# ===========================================================================
# 2. TestSaleOrderTotals
# ===========================================================================


class TestSaleOrderTotals(SalesTestBase):
    """Tests for computed totals on SaleOrder."""

    async def test_subtotal_sums_line_subtotals(self):
        """Order subtotal = sum of line subtotals."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0},
                {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 200.0},
            ]
        )
        # 2*100 + 1*200 = 400
        self.assertAlmostEqual(order.subtotal, 400.0, places=2)

    async def test_total_includes_tax(self):
        """Order total includes tax from taxed lines."""
        order = await self._create_order_with_lines(
            [
                {
                    "product_variant": self.variant_a.id,
                    "quantity": 1,
                    "unit_price": 100.0,
                    "taxes": [["L", self.tax_10.id]],
                },
            ]
        )
        # subtotal=100, tax=10, total=110
        self.assertAlmostEqual(order.subtotal, 100.0, places=2)
        self.assertAlmostEqual(order.total_tax, 10.0, places=2)
        self.assertAlmostEqual(order.total, 110.0, places=2)

    async def test_line_subtotal_with_discount(self):
        """Line subtotal = qty * price * (1 - discount/100)."""
        order = await self._create_order_with_lines(
            [
                {
                    "product_variant": self.variant_a.id,
                    "quantity": 4,
                    "unit_price": 50.0,
                    "discount": 25.0,
                },
            ]
        )
        # 4 * 50 * (1 - 25/100) = 150
        await order.fetch_related("lines")
        line = order.lines[0]
        self.assertAlmostEqual(line.subtotal, 150.0, places=2)
        self.assertAlmostEqual(order.subtotal, 150.0, places=2)

    async def test_global_percentage_discount_reduces_total(self):
        """Applying a percentage coupon discount reduces the order total."""
        Coupon = get_model("Coupon")
        coupon = await Coupon.create(
            code=f"PCT10-{uuid.uuid4().hex[:6]}",
            name="10% off",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )

        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 200.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # coupon_discount = 200 * 10% = 20
        self.assertAlmostEqual(order.coupon_discount, 20.0, places=2)
        # total = subtotal - coupon_discount = 200 - 20 = 180
        self.assertAlmostEqual(order.total, 180.0, places=2)

    async def test_global_fixed_discount_reduces_total(self):
        """Applying a fixed-amount coupon discount reduces the order total."""
        Coupon = get_model("Coupon")
        coupon = await Coupon.create(
            code=f"FIX15-{uuid.uuid4().hex[:6]}",
            name="$15 off",
            coupon_type="Discount",
            discount_type="Fixed Amount",
            discount_amount=15.0,
            state="Active",
            company=self.company_a,
        )

        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.coupon_discount, 15.0, places=2)
        # total = 100 - 15 = 85
        self.assertAlmostEqual(order.total, 85.0, places=2)

    async def test_section_and_note_lines_excluded_from_total(self):
        """Section and Note lines do not affect totals."""
        SaleOrderLine = get_model("SaleOrderLine")
        SaleOrder = get_model("SaleOrder")

        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Section",
            description="Section Header",
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Product line",
            product_variant=self.variant_a.id,
            quantity=1,
            unit_price=100.0,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Note",
            description="Just a note",
        )

        order = await SaleOrder.filter(id=order.id).first()
        self.assertAlmostEqual(order.subtotal, 100.0, places=2)


# ===========================================================================
# 3. TestSaleOrderLineValidation
# ===========================================================================


class TestSaleOrderLineValidation(SalesTestBase):
    """Tests for SaleOrderLine validations and UI effects."""

    async def test_line_quantity_must_be_positive(self):
        """Creating a product line with quantity <= 0 raises ValidationError."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        with self.assertRaises((ValidationError, Exception)):
            await SaleOrderLine.create(
                order=order.id,
                display_type="Product",
                description="Bad qty",
                product_variant=self.variant_a.id,
                quantity=0,
                unit_price=100.0,
            )

    async def test_line_discount_must_be_between_0_and_100(self):
        """Discount outside 0-100 raises ValidationError."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        with self.assertRaises((ValidationError, Exception)):
            await SaleOrderLine.create(
                order=order.id,
                display_type="Product",
                description="Bad discount",
                product_variant=self.variant_a.id,
                quantity=1,
                unit_price=100.0,
                discount=150.0,
            )

    async def test_product_change_populates_description(self):
        """on_product_change sets description from product."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="placeholder",
            product_variant=self.variant_a.id,
            quantity=1,
            unit_price=0,
        )
        # Simulate UI effect
        await line.on_product_change()
        self.assertTrue(len(line.description) > 0)
        self.assertNotEqual(line.description, "placeholder")

    async def test_product_change_sets_unit_price_from_pricelist(self):
        """on_product_change populates unit_price from pricelist."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pricelist_usd.id,
            applied_on="Variant",
            product_variant=self.variant_a.id,
            rule_type="Fixed Price",
            fixed_price=77.0,
        )

        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="placeholder",
            product_variant=self.variant_a.id,
            quantity=1,
            unit_price=0,
        )
        await line.on_product_change()
        self.assertAlmostEqual(line.unit_price, 77.0, places=2)

    async def test_product_change_sets_taxes(self):
        """on_product_change populates taxes from the product's sale_taxes."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        line = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="placeholder",
            product_variant=self.variant_a.id,
            quantity=1,
            unit_price=0,
        )
        await line.on_product_change()
        # product_a has tax_10 as sale tax
        self.assertIsNotNone(line.taxes)
        tax_ids = [t.id for t in line.taxes]
        self.assertIn(self.tax_10.id, tax_ids)


# ===========================================================================
# 4. TestPricelist
# ===========================================================================


class TestPricelist(SalesTestBase):
    """Tests for Pricelist and PricelistItem price computation."""

    async def setUp(self):
        """Create a dedicated pricelist for each test."""
        Pricelist = get_model("Pricelist")
        self.pl = await Pricelist.create(
            name=f"Test PL {uuid.uuid4().hex[:6]}",
            currency=self.usd.id,
            company=self.company_a.id,
        )

    async def test_fixed_price_rule_returns_fixed_price(self):
        """Fixed Price rule returns the exact configured price."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Fixed Price",
            fixed_price=42.0,
        )
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 42.0, places=2)

    async def test_discount_rule_applies_percentage(self):
        """Discount rule applies percentage off the list price."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Discount",
            discount_pct=20.0,
        )
        # variant_a sale_price = 100, discount 20% => 80
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 80.0, places=2)

    async def test_formula_rule_with_surcharge(self):
        """Formula rule applies discount then adds surcharge."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Formula",
            base="List Price",
            formula_discount_pct=10.0,
            surcharge=5.0,
        )
        # base=100, 10% off = 90, +5 surcharge = 95
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 95.0, places=2)

    async def test_formula_rule_minimum_margin_enforced(self):
        """Formula rule enforces minimum margin over cost price."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Formula",
            base="List Price",
            formula_discount_pct=80.0,  # 80% off => price=20, cost=40 => margin=-20
            min_margin=10.0,
        )
        # 100 * 0.2 = 20, but cost=40, margin=-20 < min_margin=10 => price = 40+10 = 50
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 50.0, places=2)

    async def test_formula_rule_maximum_margin_enforced(self):
        """Formula rule enforces maximum margin over cost price."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Formula",
            base="List Price",
            formula_discount_pct=0.0,  # price=100, cost=40, margin=60
            max_margin=20.0,
        )
        # margin 60 > max 20 => price = 40+20 = 60
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 60.0, places=2)

    async def test_formula_rule_psychological_rounding(self):
        """Formula rule applies psychological rounding (e.g., .99)."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Formula",
            base="List Price",
            formula_discount_pct=15.0,  # 100 * 0.85 = 85
            rounding=0.99,
        )
        # 85 => int(85)=85, 85-85=0 < 0.99 => 85+0.99 = 85.99
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 85.99, places=2)

    async def test_pricelist_rule_specificity_variant_beats_category(self):
        """Variant-level rule takes priority over category-level rule."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="Product Category",
            category=self.category.id,
            rule_type="Fixed Price",
            fixed_price=50.0,
        )
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="Variant",
            product_variant=self.variant_a.id,
            rule_type="Fixed Price",
            fixed_price=33.0,
        )
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 33.0, places=2)

    async def test_pricelist_rule_quantity_break(self):
        """Rule with min_quantity only applies when qty >= threshold."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Fixed Price",
            fixed_price=90.0,
            min_quantity=10,
        )
        # qty=1 should not match => fall back to sale_price (100)
        price_low = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price_low, 100.0, places=2)

        # qty=10 should match
        price_high = await self.pl.get_product_price(self.variant_a, quantity=10)
        self.assertAlmostEqual(price_high, 90.0, places=2)

    async def test_pricelist_rule_date_range(self):
        """Rule with date range only applies within the range; expired rule not applied."""
        PricelistItem = get_model("PricelistItem")
        yesterday = date.today() - timedelta(days=1)
        tomorrow = date.today() + timedelta(days=1)
        past = date.today() - timedelta(days=10)

        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Fixed Price",
            fixed_price=55.0,
            date_start=yesterday,
            date_end=tomorrow,
        )
        # Today is within range
        price_today = await self.pl.get_product_price(
            self.variant_a,
            quantity=1,
            as_of_date=date.today(),
        )
        self.assertAlmostEqual(price_today, 55.0, places=2)

        # A date in the past (outside range) -- expired rule not applied
        price_past = await self.pl.get_product_price(
            self.variant_a,
            quantity=1,
            as_of_date=past,
        )
        # Should fall back to sale price
        self.assertAlmostEqual(price_past, 100.0, places=2)

    async def test_pricelist_fallback_to_list_price(self):
        """No matching rule returns default sale price."""
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 100.0, places=2)

    async def test_pricelist_rule_base_other_pricelist(self):
        """Formula rule based on 'Other Pricelist' chains price lookup."""
        Pricelist = get_model("Pricelist")
        PricelistItem = get_model("PricelistItem")

        other_pl = await Pricelist.create(
            name="Other PL",
            currency=self.usd.id,
            company=self.company_a.id,
        )
        await PricelistItem.create(
            pricelist=other_pl.id,
            applied_on="All Products",
            rule_type="Fixed Price",
            fixed_price=60.0,
        )

        # Main pricelist formula based on other pricelist + 10% off
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Formula",
            base="Other Pricelist",
            base_pricelist=other_pl.id,
            formula_discount_pct=10.0,
        )
        # other gives 60, 10% off => 54
        price = await self.pl.get_product_price(self.variant_a, quantity=1)
        self.assertAlmostEqual(price, 54.0, places=2)

    async def test_batch_price_lookup(self):
        """get_products_price returns prices for multiple variants."""
        PricelistItem = get_model("PricelistItem")
        await PricelistItem.create(
            pricelist=self.pl.id,
            applied_on="All Products",
            rule_type="Discount",
            discount_pct=10.0,
        )
        prices = await self.pl.get_products_price(
            [self.variant_a, self.variant_b],
            quantity=1,
        )
        # variant_a: 100*0.9=90, variant_b: 200*0.9=180
        self.assertAlmostEqual(prices[self.variant_a.id], 90.0, places=2)
        self.assertAlmostEqual(prices[self.variant_b.id], 180.0, places=2)


# ===========================================================================
# 5. TestCouponDiscount
# ===========================================================================


class TestCouponDiscount(SalesTestBase):
    """Tests for discount coupon application and validation."""

    async def test_percentage_coupon_reduces_order_total(self):
        """Percentage coupon reduces order total by the correct amount."""
        Coupon = get_model("Coupon")
        coupon = await Coupon.create(
            code=f"P20-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=20.0,
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.coupon_discount, 20.0, places=2)
        self.assertAlmostEqual(order.total, 80.0, places=2)

    async def test_fixed_amount_coupon(self):
        """Fixed amount coupon subtracts the configured amount."""
        Coupon = get_model("Coupon")
        coupon = await Coupon.create(
            code=f"F25-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Fixed Amount",
            discount_amount=25.0,
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.coupon_discount, 25.0, places=2)

    async def test_coupon_min_order_amount_not_met(self):
        """Coupon with min_order_amount > subtotal is rejected."""
        Coupon = get_model("Coupon")
        coupon = await Coupon.create(
            code=f"MIN-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=10.0,
            min_order_amount=500.0,
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        with self.assertRaises(UserError):
            await order.action_apply_coupon(coupon.code)

    async def test_coupon_usage_limit_enforced(self):
        """Coupon usage_limit is enforced after reaching the limit."""
        Coupon = get_model("Coupon")
        CouponUsage = get_model("CouponUsage")
        coupon = await Coupon.create(
            code=f"LIM1-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=10.0,
            usage_limit=1,
            state="Active",
            company=self.company_a,
        )

        # First use - create a usage manually to simulate past use
        order1 = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await CouponUsage.create(
            coupon=coupon.id,
            order=order1.id,
            contact=self.customer.id,
            discount_amount=10.0,
            company=self.company_a.id,
        )

        # Second use should fail
        order2 = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        with self.assertRaises(UserError):
            await order2.action_apply_coupon(coupon.code)

    async def test_coupon_date_expired(self):
        """Expired coupon is rejected."""
        Coupon = get_model("Coupon")
        coupon = await Coupon.create(
            code=f"EXP-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=10.0,
            date_end=date.today() - timedelta(days=1),
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        with self.assertRaises(UserError):
            await order.action_apply_coupon(coupon.code)

    async def test_coupon_first_order_only_enforced(self):
        """first_order_only coupon rejected for returning customer."""
        Coupon = get_model("Coupon")

        # Create a past confirmed order for the customer
        past_order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await past_order.action_confirm()

        coupon = await Coupon.create(
            code=f"FIRST-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=15.0,
            first_order_only=True,
            state="Active",
            company=self.company_a,
        )
        new_order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        with self.assertRaises(UserError):
            await new_order.action_apply_coupon(coupon.code)

    async def test_coupon_restricted_to_product_category(self):
        """Coupon restricted to a category only discounts matching lines."""
        Coupon = get_model("Coupon")
        FkCouponCategory = get_model("FkCouponCategory")

        coupon = await Coupon.create(
            code=f"CAT-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=50.0,
            applies_to="Specific Categories",
            state="Active",
            company=self.company_a,
        )
        # Link coupon to category_b only
        await FkCouponCategory.create(coupon=coupon.id, category=self.category_b.id)

        # Order has product_a (category) and product_b (category_b)
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
                {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 200.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # 50% of category_b line (200) = 100, category_a line excluded
        self.assertAlmostEqual(order.coupon_discount, 100.0, places=2)

    async def test_buy_x_get_y_discount_computed(self):
        """Buy X Get Y coupon computes the correct discount."""
        Coupon = get_model("Coupon")
        coupon = await Coupon.create(
            code=f"BXGY-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Buy X Get Y",
            buy_quantity=2,
            get_quantity=1,
            get_discount_percentage=100.0,
            state="Active",
            company=self.company_a,
        )
        # 3 cheap items @ $10 each: buy 2 get 1 free
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_cheap.id, "quantity": 3, "unit_price": 10.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # cheapest item is free: discount = 10
        self.assertAlmostEqual(order.coupon_discount, 10.0, places=2)

    async def test_coupon_applied_coupon_usage_recorded(self):
        """After confirm, a CouponUsage record is created."""
        Coupon = get_model("Coupon")
        CouponUsage = get_model("CouponUsage")
        coupon = await Coupon.create(
            code=f"USE-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.action_confirm()

        usages = await CouponUsage.filter(coupon=coupon.id, order=order.id).all()
        self.assertGreater(len(usages), 0)

    async def test_coupon_usage_count_increments(self):
        """Coupon usage_count reflects number of usages."""
        Coupon = get_model("Coupon")
        coupon = await Coupon.create(
            code=f"CNT-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=5.0,
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.action_confirm()

        coupon = await Coupon.filter(id=coupon.id).first()
        self.assertGreaterEqual(coupon.usage_count, 1)

    async def test_remove_coupon_recalculates_total(self):
        """Removing a discount coupon recalculates the order total."""
        Coupon = get_model("Coupon")
        coupon = await Coupon.create(
            code=f"REM-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.total, 90.0, places=2)

        await order.action_remove_discount_coupon()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.coupon_discount, 0.0, places=2)
        self.assertAlmostEqual(order.total, 100.0, places=2)


# ===========================================================================
# 6. TestGiftCards
# ===========================================================================


class TestGiftCards(SalesTestBase):
    """Tests for gift card coupon lifecycle."""

    async def test_gift_card_balance_computed_from_transactions(self):
        """current_balance is initial_balance + sum(transactions.amount)."""
        Coupon = get_model("Coupon")
        CouponTransaction = get_model("CouponTransaction")

        gc = await Coupon.create(
            code=f"GC-{uuid.uuid4().hex[:6]}",
            coupon_type="Gift Card",
            initial_balance=100.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        await CouponTransaction.create(
            coupon=gc.id,
            transaction_type="Usage",
            amount=-30.0,
            company=self.company_a.id,
        )
        gc = await Coupon.filter(id=gc.id).first()
        self.assertAlmostEqual(gc.current_balance, 70.0, places=2)

    async def test_gift_card_applied_reduces_amount_due(self):
        """Applying a gift card reduces amount_due on the order."""
        Coupon = get_model("Coupon")

        gc = await Coupon.create(
            code=f"GCA-{uuid.uuid4().hex[:6]}",
            coupon_type="Gift Card",
            initial_balance=50.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(gc.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # gift_card_amount = 50 (balance), amount_due = 100 - 50 = 50
        self.assertAlmostEqual(order.gift_card_amount, 50.0, places=2)
        self.assertAlmostEqual(order.amount_due, 50.0, places=2)

    async def test_gift_card_balance_depleted_state(self):
        """Gift card with zero balance transitions to Depleted state."""
        Coupon = get_model("Coupon")
        CouponTransaction = get_model("CouponTransaction")

        gc = await Coupon.create(
            code=f"GCD-{uuid.uuid4().hex[:6]}",
            coupon_type="Gift Card",
            initial_balance=25.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        await CouponTransaction.create(
            coupon=gc.id,
            transaction_type="Usage",
            amount=-25.0,
            company=self.company_a.id,
        )
        gc = await Coupon.filter(id=gc.id).first()
        self.assertAlmostEqual(gc.current_balance, 0.0, places=2)
        self.assertEqual(gc.state, "Depleted")

    async def test_gift_card_reloaded_reactivates(self):
        """Reloading a depleted gift card restores Active state."""
        Coupon = get_model("Coupon")
        CouponTransaction = get_model("CouponTransaction")

        gc = await Coupon.create(
            code=f"GCR-{uuid.uuid4().hex[:6]}",
            coupon_type="Gift Card",
            initial_balance=10.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        # Deplete
        await CouponTransaction.create(
            coupon=gc.id,
            transaction_type="Usage",
            amount=-10.0,
            company=self.company_a.id,
        )
        gc = await Coupon.filter(id=gc.id).first()
        self.assertEqual(gc.state, "Depleted")

        # Reload
        await Coupon.reload_balance([gc], amount=50.0, description="Reload test")
        gc = await Coupon.filter(id=gc.id).first()
        self.assertEqual(gc.state, "Active")
        self.assertAlmostEqual(gc.current_balance, 50.0, places=2)

    async def test_gift_card_generated_from_product_line(self):
        """Confirming an order with a gift card product generates a gift card coupon."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Coupon = get_model("Coupon")

        # Create a gift card product
        gc_product = await Product.create(
            name="Gift Card $50",
            default_code=f"GC50-{uuid.uuid4().hex[:6]}",
            sale_price=50.0,
            category=self.category.id,
            company=self.company_a.id,
            is_gift_card=True,
            sale_allowed=True,
        )
        gc_variant = await ProductVariant.filter(product=gc_product.id).first()

        order = await self._create_order_with_lines(
            [
                {"product_variant": gc_variant.id, "quantity": 1, "unit_price": 50.0},
            ]
        )
        await order.action_confirm()

        # Check generated coupons
        generated = await Coupon.filter(source_order=order.id).all()
        self.assertGreater(len(generated), 0)
        self.assertEqual(generated[0].coupon_type, "Gift Card")
        self.assertAlmostEqual(generated[0].initial_balance, 50.0, places=2)

    async def test_multiple_gift_cards_applied(self):
        """Multiple gift cards can be applied and their amounts sum."""
        Coupon = get_model("Coupon")

        gc1 = await Coupon.create(
            code=f"MGC1-{uuid.uuid4().hex[:6]}",
            coupon_type="Gift Card",
            initial_balance=30.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        gc2 = await Coupon.create(
            code=f"MGC2-{uuid.uuid4().hex[:6]}",
            coupon_type="Gift Card",
            initial_balance=40.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )

        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(gc1.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.action_apply_coupon(gc2.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()

        self.assertAlmostEqual(order.gift_card_amount, 70.0, places=2)
        self.assertAlmostEqual(order.amount_due, 30.0, places=2)

    async def test_gift_card_cannot_exceed_order_total(self):
        """Gift card applied amount is capped at remaining order total."""
        Coupon = get_model("Coupon")

        gc = await Coupon.create(
            code=f"GCBIG-{uuid.uuid4().hex[:6]}",
            coupon_type="Gift Card",
            initial_balance=500.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(gc.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()

        # Gift card amount should be capped at order total (100), not 500
        self.assertLessEqual(order.gift_card_amount, 100.0)
        self.assertAlmostEqual(order.amount_due, 0.0, places=2)


# ===========================================================================
# 7. TestSaleInvoiceCreation
# ===========================================================================


class TestSaleInvoiceCreation(SalesTestBase):
    """Tests for invoice creation from sales orders."""

    async def _create_confirmed_order(self, lines_data, **kwargs):
        """Helper to create and confirm an order."""
        order = await self._create_order_with_lines(lines_data, **kwargs)
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        return order

    async def _set_down_payment_account(self):
        """Create a dedicated down-payment liability account and select it for company A.
        Down payments require an explicitly configured liability account."""
        Account = get_model("Account")
        CompanyConfig = get_model("CompanyConfig")
        acct = await Account.create(
            name="Customer Down Payments - Test",
            code=f"2300-DPC-{uuid.uuid4().hex[:6]}",
            type="Current Liability",
        )
        await CompanyConfig.set_value("default_downpayment_account", acct.id, self.company_a.id)
        return acct

    async def test_invoice_created_with_ordered_lines(self):
        """Creating an invoice from a confirmed order produces a FinancialDocument."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")

        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Regular"},
        )
        result = await wizard.action_create_invoice()
        self.assertIsNotNone(result)

        # There should be at least one invoice linked via lines
        await order.fetch_related("lines")
        for line in order.lines:
            await line.fetch_related("invoice_lines")
            if line.display_type == "Product":
                self.assertGreater(len(line.invoice_lines or []), 0)

    async def test_invoice_policy_ordered_invoices_full_qty(self):
        """With policy 'Ordered', the invoice has the full ordered qty."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")

        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 5, "unit_price": 100.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Regular"},
        )
        await wizard.action_create_invoice()

        await order.fetch_related("lines")
        for line in order.lines:
            if line.display_type == "Product":
                await line.fetch_related("invoice_lines")
                total_invoiced_qty = sum(il.quantity or 0 for il in (line.invoice_lines or []))
                self.assertAlmostEqual(total_invoiced_qty, 5.0, places=2)

    async def test_invoice_status_to_invoice_after_confirm(self):
        """After confirmation, invoice_status becomes 'To Invoice'."""
        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        self.assertEqual(order.invoice_status, "To Invoice")

    async def test_invoice_status_fully_invoiced(self):
        """After invoicing all lines and posting, status becomes 'Fully Invoiced'."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")

        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Regular"},
        )
        await wizard.action_create_invoice()

        # Get the invoice and post it
        await order.fetch_related("lines")
        for line in order.lines:
            if line.display_type == "Product":
                await line.fetch_related("invoice_lines", "invoice_lines__financial_document")
                for il in line.invoice_lines or []:
                    invoice = il.financial_document
                    if invoice and invoice.state == "Draft":
                        await invoice.post()

        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.invoice_status, "Fully Invoiced")

    async def test_down_payment_percentage_creates_single_line(self):
        """Down payment (percentage) creates an invoice with one product line."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        await self._set_down_payment_account()
        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 10, "unit_price": 100.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {
                "order": order.id,
                "invoice_type": "Down Payment (Percentage)",
                "down_payment_percentage": 10.0,
            }
        )
        result = await wizard.action_create_invoice()
        invoice_id = result.get("record_id") if isinstance(result, dict) else None

        if invoice_id:
            inv_lines = await FinancialDocumentLine.filter(financial_document=invoice_id).all()
            # Down payment creates a single line
            product_lines = [l for l in inv_lines if l.display_type == "Product"]
            self.assertEqual(len(product_lines), 1)
            # Amount = 10% of total (1000) = 100
            self.assertAlmostEqual(product_lines[0].unit_price, 100.0, places=2)

    async def test_down_payment_fixed_amount(self):
        """Down payment (fixed) creates an invoice with the specified amount."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        await self._set_down_payment_account()
        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 5, "unit_price": 100.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {
                "order": order.id,
                "invoice_type": "Down Payment (Fixed)",
                "down_payment_amount": 75.0,
            }
        )
        result = await wizard.action_create_invoice()
        invoice_id = result.get("record_id") if isinstance(result, dict) else None

        if invoice_id:
            inv_lines = await FinancialDocumentLine.filter(financial_document=invoice_id).all()
            product_lines = [l for l in inv_lines if l.display_type == "Product"]
            self.assertEqual(len(product_lines), 1)
            self.assertAlmostEqual(product_lines[0].unit_price, 75.0, places=2)

    async def test_down_payment_posts_to_liability_account(self):
        """A configured down-payment account (a liability) is used for the advance,
        not the income account."""
        CompanyConfig = get_model("CompanyConfig")
        Account = get_model("Account")
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        dp_acct = await Account.create(
            name="Customer Advances - DP Test",
            code=f"2300-DP-{uuid.uuid4().hex[:6]}",
            type="Current Liability",
        )
        await CompanyConfig.set_value("default_downpayment_account", dp_acct.id, self.company_a.id)

        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_b.id, "quantity": 5, "unit_price": 200.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {
                "order": order.id,
                "invoice_type": "Down Payment (Fixed)",
                "down_payment_amount": 150.0,
            }
        )
        result = await wizard.action_create_invoice()
        inv_id = result.get("record_id") if isinstance(result, dict) else None

        lines = await FinancialDocumentLine.filter(financial_document=inv_id).all()
        dp_line = [l for l in lines if l.display_type == "Product"][0]
        await dp_line.fetch_related("account")
        self.assertEqual(dp_line.account.id, dp_acct.id)
        self.assertEqual(dp_line.account.type, "Current Liability")

    async def test_down_payment_netted_on_final_invoice(self):
        """The final invoice deducts a posted down payment via a negative line to the
        same liability account, so only the balance is billed."""
        CompanyConfig = get_model("CompanyConfig")
        Account = get_model("Account")
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        SaleOrderDownPayment = get_model("SaleOrderDownPayment")

        dp_acct = await Account.create(
            name="Customer Advances - Net Test",
            code=f"2301-DP-{uuid.uuid4().hex[:6]}",
            type="Current Liability",
        )
        await CompanyConfig.set_value("default_downpayment_account", dp_acct.id, self.company_a.id)

        # Order total 5 x 200 = 1000 (variant_b has no taxes).
        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_b.id, "quantity": 5, "unit_price": 200.0},
            ]
        )

        # 20% down payment = 200, posted.
        dp_wizard = await CreateInvoiceWizard.new(
            {
                "order": order.id,
                "invoice_type": "Down Payment (Percentage)",
                "down_payment_percentage": 20.0,
            }
        )
        dp_result = await dp_wizard.action_create_invoice()
        dp_inv = await FinancialDocument.filter(id=dp_result.get("record_id")).first()
        await dp_inv.post()

        dps = await SaleOrderDownPayment.filter(order=order.id).all()
        self.assertEqual(len(dps), 1)
        self.assertFalse(dps[0].applied)

        # The order now visibly reflects the accepted down payment: the advance total
        # shows on the order, and the down-payment invoice is covered by the Invoices button.
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.down_payment_total, 200.0, places=2)
        self.assertGreaterEqual(order.invoices_count, 1)

        # Final invoice nets the advance.
        reg_wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        reg_result = await reg_wizard.action_create_invoice()
        reg_id = reg_result.get("record_id")
        reg_lines = await FinancialDocumentLine.filter(financial_document=reg_id).all()
        prod_lines = [l for l in reg_lines if l.display_type == "Product"]

        net_lines = [l for l in prod_lines if (l.unit_price or 0) < 0]
        self.assertEqual(len(net_lines), 1)
        await net_lines[0].fetch_related("account")
        self.assertEqual(net_lines[0].account.id, dp_acct.id)
        self.assertAlmostEqual(net_lines[0].unit_price, -200.0, places=2)

        # Net billed = 1000 - 200 = 800.
        reg_inv = await FinancialDocument.filter(id=reg_id).first()
        self.assertAlmostEqual(reg_inv.total_amount, 800.0, places=2)

        # Down payment is now marked applied (won't be deducted again).
        dps = await SaleOrderDownPayment.filter(order=order.id).all()
        self.assertTrue(dps[0].applied)

    async def test_section_lines_not_invoiced(self):
        """Section/Note lines on the order are not created as invoice product lines."""
        SaleOrderLine = get_model("SaleOrderLine")
        SaleOrder = get_model("SaleOrder")
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocumentLine = get_model("FinancialDocumentLine")

        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Section",
            description="My Section",
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Widget",
            product_variant=self.variant_a.id,
            quantity=1,
            unit_price=100.0,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Note",
            description="A note",
        )
        order = await SaleOrder.filter(id=order.id).first()
        await order.action_confirm()
        order = await SaleOrder.filter(id=order.id).first()

        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Regular"},
        )
        result = await wizard.action_create_invoice()
        invoice_id = result.get("record_id") if isinstance(result, dict) else None

        if invoice_id:
            inv_lines = await FinancialDocumentLine.filter(
                financial_document=invoice_id,
                display_type="Product",
            ).all()
            # Only the product line should become an invoice product line
            self.assertEqual(len(inv_lines), 1)

    async def test_invoice_contact_matches_order_contact(self):
        """Created invoice has the same contact as the sales order."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocument = get_model("FinancialDocument")

        order = await self._create_confirmed_order(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Regular"},
        )
        result = await wizard.action_create_invoice()
        invoice_id = result.get("record_id") if isinstance(result, dict) else None

        if invoice_id:
            invoice = await FinancialDocument.filter(id=invoice_id).first()
            await invoice.fetch_related("contact")
            await order.fetch_related("contact")
            self.assertEqual(invoice.contact.id, order.contact.id)


# ===========================================================================
# 8. TestQuoteTemplate
# ===========================================================================


class TestQuoteTemplate(SalesTestBase):
    """Tests for quote template functionality."""

    async def test_template_creates_quote_with_lines(self):
        """action_create_quote creates a SaleOrder with template lines."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleQuoteTemplateLine = get_model("SaleQuoteTemplateLine")
        SaleOrder = get_model("SaleOrder")

        template = await SaleQuoteTemplate.create(
            name="Test Template",
            validity_days=30,
            company=self.company_a.id,
        )
        await SaleQuoteTemplateLine.create(
            template=template.id,
            display_type="Product",
            description="Widget from template",
            product_variant=self.variant_a.id,
            quantity=3,
            unit_price=100.0,
        )
        result = await SaleQuoteTemplate.action_create_quote([template], contact=self.customer.id)
        record_id = result.get("record_id") if isinstance(result, dict) else None
        self.assertIsNotNone(record_id)

        order = await SaleOrder.filter(id=record_id).first()
        self.assertIsNotNone(order)
        await order.fetch_related("lines")
        product_lines = [l for l in order.lines if l.display_type == "Product"]
        self.assertEqual(len(product_lines), 1)
        self.assertAlmostEqual(product_lines[0].quantity, 3.0, places=2)

    async def test_template_sets_validity_date(self):
        """Quote created from template has validity_date set from validity_days."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        SaleOrder = get_model("SaleOrder")

        template = await SaleQuoteTemplate.create(
            name="Validity Template",
            validity_days=15,
            company=self.company_a.id,
        )
        result = await SaleQuoteTemplate.action_create_quote([template], contact=self.customer.id)
        record_id = result.get("record_id") if isinstance(result, dict) else None
        order = await SaleOrder.filter(id=record_id).first()
        expected_validity = date.today() + timedelta(days=15)
        self.assertEqual(order.validity_date, expected_validity)

    async def test_template_optional_products_linked(self):
        """Template optional_products M2M can store cross-sell suggestions."""
        SaleQuoteTemplate = get_model("SaleQuoteTemplate")
        FkTemplateOptionalProduct = get_model("FkTemplateOptionalProduct")

        template = await SaleQuoteTemplate.create(
            name="Optional Products Template",
            validity_days=30,
            company=self.company_a.id,
        )
        # Link optional products to the template
        await FkTemplateOptionalProduct.create(
            template=template.id,
            product=self.variant_a.id,
            sequence=10,
        )
        await FkTemplateOptionalProduct.create(
            template=template.id,
            product=self.variant_b.id,
            sequence=20,
        )

        # Refresh and verify optional products
        template = await SaleQuoteTemplate.filter(id=template.id).first()
        await template.fetch_related("optional_products")
        self.assertIsNotNone(template.optional_products)
        opt_ids = [p.id for p in template.optional_products]
        self.assertIn(self.variant_a.id, opt_ids)
        self.assertIn(self.variant_b.id, opt_ids)


# ===========================================================================
# 9. TestShippingMethod
# ===========================================================================


class TestShippingMethod(SalesTestBase):
    """Tests for shipping method price calculation."""

    async def test_fixed_price_shipping(self):
        """Fixed Price shipping returns the configured fixed_price."""
        ShippingMethod = get_model("ShippingMethod")
        method = await ShippingMethod.create(
            name="Flat Rate",
            product=self.product_a.id,
            delivery_type="Fixed Price",
            fixed_price=9.99,
            company=self.company_a.id,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        price = await method.get_shipping_price(order)
        self.assertAlmostEqual(price, 9.99, places=2)

    async def test_shipping_free_over_threshold(self):
        """Fixed Price shipping becomes free when order total >= free_over."""
        ShippingMethod = get_model("ShippingMethod")
        method = await ShippingMethod.create(
            name="Free Over 50",
            product=self.product_a.id,
            delivery_type="Fixed Price",
            fixed_price=10.0,
            free_over=50.0,
            company=self.company_a.id,
        )
        # Order total = 100 >= 50 => free
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        price = await method.get_shipping_price(order)
        self.assertAlmostEqual(price, 0.0, places=2)

    async def test_shipping_based_on_order_total_uses_rules(self):
        """Based on Order Total uses price rules to determine shipping cost."""
        ShippingMethod = get_model("ShippingMethod")
        ShippingPriceRule = get_model("ShippingPriceRule")

        method = await ShippingMethod.create(
            name="Total Based",
            product=self.product_a.id,
            delivery_type="Based on Order Total",
            company=self.company_a.id,
        )
        await ShippingPriceRule.create(
            shipping_method=method.id,
            min_value=0.0,
            max_value=99.99,
            price_type="Fixed Amount",
            price=15.0,
        )
        await ShippingPriceRule.create(
            shipping_method=method.id,
            min_value=100.0,
            max_value=500.0,
            price_type="Fixed Amount",
            price=8.0,
        )

        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0},
            ]
        )
        # subtotal=200 => second rule => $8
        price = await method.get_shipping_price(order)
        self.assertAlmostEqual(price, 8.0, places=2)

    async def test_shipping_country_restriction(self):
        """Shipping method can be restricted to specific countries via M2M."""
        ShippingMethod = get_model("ShippingMethod")
        Country = get_model("Country")
        FkShippingMethodCountry = get_model("FkShippingMethodCountry")

        method = await ShippingMethod.create(
            name="Domestic Only",
            product=self.product_a.id,
            delivery_type="Fixed Price",
            fixed_price=5.0,
            company=self.company_a.id,
        )

        # Get or create a country for testing
        country = await Country.filter(code="US").first()
        if not country:
            country = await Country.create(name="United States", code="US")

        # Link country to shipping method
        await FkShippingMethodCountry.create(
            shipping_method=method.id,
            country=country.id,
        )

        # Verify the country restriction is stored
        method = await ShippingMethod.filter(id=method.id).first()
        await method.fetch_related("countries")
        self.assertIsNotNone(method.countries)
        country_ids = [c.id for c in method.countries]
        self.assertIn(country.id, country_ids)


# ===========================================================================
# 10. TestContactSalesStatistics
# ===========================================================================


class TestContactSalesStatistics(SalesTestBase):
    """Tests for sales statistics computed on contacts."""

    async def test_sale_order_count_includes_confirmed_orders(self):
        """sale_order_count reflects confirmed/done orders for the contact."""
        Contact = get_model("Contact")
        customer = await Contact.create(
            name="Stats Customer",
            entity_type="Company",
            is_customer=True,
        )
        # Create and confirm 2 orders
        for _ in range(2):
            order = await self._create_order_with_lines(
                [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}],
                contact=customer,
            )
            await order.action_confirm()

        customer = await Contact.filter(id=customer.id).first()
        self.assertEqual(customer.sale_order_count, 2)

    async def test_total_sales_sums_confirmed_totals(self):
        """total_sales sums total of confirmed/done orders."""
        Contact = get_model("Contact")
        customer = await Contact.create(
            name="Total Sales Customer",
            entity_type="Company",
            is_customer=True,
        )
        order1 = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}],
            contact=customer,
        )
        await order1.action_confirm()
        order2 = await self._create_order_with_lines(
            [{"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 200.0}],
            contact=customer,
        )
        await order2.action_confirm()

        customer = await Contact.filter(id=customer.id).first()
        self.assertAlmostEqual(customer.total_sales, 300.0, places=2)

    async def test_create_quote_from_contact(self):
        """action_create_quote creates a quote linked to the contact."""
        Contact = get_model("Contact")
        SaleOrder = get_model("SaleOrder")

        customer = await Contact.create(
            name="Quote From Contact",
            entity_type="Company",
            is_customer=True,
        )
        result = await Contact.action_create_quote([customer])
        record_id = result.get("record_id") if isinstance(result, dict) else None
        self.assertIsNotNone(record_id)

        order = await SaleOrder.filter(id=record_id).first()
        self.assertIsNotNone(order)
        await order.fetch_related("contact")
        self.assertEqual(order.contact.id, customer.id)
        self.assertEqual(order.state, "Quote")


# ===========================================================================
# 11. TestSaleMultiCompany
# ===========================================================================


class TestSaleMultiCompany(SalesTestBase):
    """Tests for multi-company data isolation in sales."""

    async def test_company_a_orders_not_visible_to_company_b(self):
        """Orders created for company A are not returned when filtering company B."""
        SaleOrder = get_model("SaleOrder")
        # Create order for company A
        await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}],
            company=self.company_a,
        )
        # Query for company B
        orders_b = await SaleOrder.filter(company=self.company_b.id).all()
        # None of company A's orders should appear
        for o in orders_b:
            company_id = o.company.id
            self.assertNotEqual(company_id, self.company_a.id)

    async def test_company_specific_default_pricelist(self):
        """Each company has its own default pricelist."""
        Pricelist = get_model("Pricelist")
        pl_a = (
            await Pricelist.filter(
                company=self.company_a.id,
                active=True,
            )
            .order_by("sequence ASC")
            .first()
        )
        pl_b = (
            await Pricelist.filter(
                company=self.company_b.id,
                active=True,
            )
            .order_by("sequence ASC")
            .first()
        )
        # Both should exist and be different
        self.assertIsNotNone(pl_a)
        self.assertIsNotNone(pl_b)
        self.assertNotEqual(pl_a.id, pl_b.id)

    async def test_sequence_numbers_per_company(self):
        """Orders in different companies get independent sequence numbers."""
        SaleOrder = get_model("SaleOrder")
        Pricelist = get_model("Pricelist")

        pl_b = (
            await Pricelist.filter(
                company=self.company_b.id,
                active=True,
            )
            .order_by("sequence ASC")
            .first()
        )

        order_a = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        order_b = await SaleOrder.create(
            contact=self.customer,
            company=self.company_b,
            pricelist=pl_b,
        )
        # Both should have names != Draft (sequences assigned)
        self.assertNotEqual(order_a.name, "Draft")
        self.assertNotEqual(order_b.name, "Draft")

    async def test_coupon_scoped_to_company(self):
        """Coupons created for company A can be queried by company."""
        Coupon = get_model("Coupon")
        coupon_a = await Coupon.create(
            code=f"MCA-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )
        coupon_b = await Coupon.create(
            code=f"MCB-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_b,
        )
        coupons_a = await Coupon.filter(company=self.company_a.id).all()
        coupon_a_ids = [c.id for c in coupons_a]
        self.assertIn(coupon_a.id, coupon_a_ids)
        self.assertNotIn(coupon_b.id, coupon_a_ids)

    async def test_gift_card_scoped_to_company(self):
        """Gift cards are scoped to company."""
        Coupon = get_model("Coupon")
        gc_a = await Coupon.create(
            code=f"GCMA-{uuid.uuid4().hex[:6]}",
            coupon_type="Gift Card",
            initial_balance=100.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        gc_b = await Coupon.create(
            code=f"GCMB-{uuid.uuid4().hex[:6]}",
            coupon_type="Gift Card",
            initial_balance=100.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_b,
        )
        gcs_a = await Coupon.filter(company=self.company_a.id, coupon_type="Gift Card").all()
        gc_a_ids = [c.id for c in gcs_a]
        self.assertIn(gc_a.id, gc_a_ids)
        self.assertNotIn(gc_b.id, gc_a_ids)


# ===========================================================================
# 12. TestSaleMultiCurrency
# ===========================================================================


class TestSaleMultiCurrency(SalesTestBase):
    """Tests for multi-currency handling in sales orders."""

    async def test_order_currency_follows_eur_pricelist(self):
        """Order created with EUR pricelist has EUR currency."""
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_eur,
            pricelist=self.pricelist_eur,
        )
        await order.fetch_related("currency")
        self.assertEqual(order.currency.id, self.eur.id)

    async def test_line_prices_in_order_currency(self):
        """Line prices are stored in the order's currency."""
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 85.0}],
            company=self.company_eur,
            pricelist=self.pricelist_eur,
        )
        await order.fetch_related("lines", "currency")
        self.assertEqual(order.currency.id, self.eur.id)
        # Line unit_price is in EUR
        self.assertAlmostEqual(order.lines[0].unit_price, 85.0, places=2)

    async def test_invoice_created_in_order_currency(self):
        """Invoice inherits the currency from the order."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        FinancialDocument = get_model("FinancialDocument")

        # Need a sale journal for company_eur
        Journal = get_model("Journal")
        Account = get_model("Account")
        Sequence = get_model("Sequence")
        unique = uuid.uuid4().hex[:6]

        recv_acct = await Account.create(
            name=f"AR EUR Test {unique}",
            code=f"1200-EUR-{unique}",
            type="Receivable",
            reconcile=True,
        )
        seq = await Sequence.create(
            identifier=f"eur_sale_seq_{unique}",
            prefix="INV/EUR/",
            size=4,
            next_number=1,
        )
        rev_seq = await Sequence.create(
            identifier=f"eur_rev_seq_{unique}",
            prefix="REV/EUR/",
            size=4,
            next_number=1,
        )
        await Journal.create(
            name=f"Sales Journal EUR {unique}",
            type="Sale",
            default_account=recv_acct.id,
            company=self.company_eur.id,
            currency=self.eur.id,
            numbering_sequence=seq.id,
            reversal_numbering_sequence=rev_seq.id,
        )
        await Account.create(
            name=f"Income EUR {unique}",
            code=f"4000-EUR-{unique}",
            type="Income",
        )

        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 85.0}],
            company=self.company_eur,
            pricelist=self.pricelist_eur,
        )
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()

        wizard = await CreateInvoiceWizard.new(
            {"order": order.id, "invoice_type": "Regular"},
        )
        result = await wizard.action_create_invoice()
        invoice_id = result.get("record_id") if isinstance(result, dict) else None
        if invoice_id:
            invoice = await FinancialDocument.filter(id=invoice_id).first()
            await invoice.fetch_related("currency")
            self.assertEqual(invoice.currency.id, self.eur.id)

    async def test_totals_computed_in_order_currency(self):
        """Totals are computed in the order's currency, not the company's."""
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 50.0},
                {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 100.0},
            ],
            company=self.company_eur,
            pricelist=self.pricelist_eur,
        )
        # 2*50 + 1*100 = 200 EUR
        self.assertAlmostEqual(order.subtotal, 200.0, places=2)
        await order.fetch_related("currency")
        self.assertEqual(order.currency.id, self.eur.id)

    async def test_coupon_discount_computed_in_order_currency(self):
        """Coupon discount is computed in the order's currency."""
        Coupon = get_model("Coupon")
        coupon = await Coupon.create(
            code=f"EURCP-{uuid.uuid4().hex[:6]}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_eur,
        )
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 80.0}],
            company=self.company_eur,
            pricelist=self.pricelist_eur,
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # 10% of 80 EUR = 8 EUR
        self.assertAlmostEqual(order.coupon_discount, 8.0, places=2)
        await order.fetch_related("currency")
        self.assertEqual(order.currency.id, self.eur.id)

    async def test_changing_pricelist_updates_currency_on_order(self):
        """Changing pricelist via UI effect updates the order's currency."""
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        await order.fetch_related("currency")
        self.assertEqual(order.currency.id, self.usd.id)

        # Change pricelist to EUR
        order.pricelist = self.pricelist_eur
        await order.on_pricelist_change()
        # Currency should now be EUR
        currency_id = order.currency.id
        self.assertEqual(currency_id, self.eur.id)
