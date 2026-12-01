# SPDX-License-Identifier: Apache-2.0
"""A coupon reduces the price, so the tax falls with it; a gift card is a payment.

Coupons and automatic promotions used to come off the order TOTAL after tax was charged
on the full price: a 100 item at 20% with a 20% coupon totalled 100 instead of 96, the
customer overpaid by 4, and the books carried 20 of tax where 16 was due. Tax is charged
on what the customer pays (EU VAT Directive art. 79, and the same rule in GST and US
sales tax for a seller's own coupon). The discount is spread over the lines it applies
to, and each line is taxed on what is left of it; the invoice splits it by tax set so its
tax matches the order's to the cent. A gift card is tendered against the total — the
goods are still sold at full price — and does not touch tax.
"""

import uuid

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase
from fullfinity.modules.promotions.models._allocation import allocate_rounded


class CouponTaxTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        unique = uuid.uuid4().hex[:6]
        cls.company = await get_user_company(None)
        Tax = get_model("Tax")
        cls.vat20 = await Tax.create(name=f"Coupon VAT 20 {unique}", rate=20.0, applies_on="Both")
        cls.vat0 = await Tax.create(name=f"Coupon VAT 0 {unique}", rate=0.0, applies_on="Both")
        account = await get_model("Account").create(
            name=f"Coupon VAT {unique}", code=f"2250-{unique}", type="Current Liability"
        )
        for tax in (cls.vat20, cls.vat0):
            await get_model("TaxDistribution").create(
                tax=tax.id, account=account.id, refund_account=account.id, percentage=100.0
            )
        cls.contact = await get_model("Contact").create(
            name=f"Coupon Customer {unique}", is_customer=True
        )
        Product = get_model("Product")
        cls.taxed = await Product.create(
            name=f"Taxed Good {unique}", sale_price=100.0, sale_allowed=True, track_inventory=False
        )
        await cls.taxed.update(sale_taxes=[["set", [cls.vat20.id]]])
        cls.untaxed = await Product.create(
            name=f"Zero Good {unique}", sale_price=100.0, sale_allowed=True, track_inventory=False
        )
        await cls.untaxed.update(sale_taxes=[["set", [cls.vat0.id]]])
        Variant = get_model("ProductVariant")
        cls.taxed_variant = await Variant.filter(product=cls.taxed.id).first()
        cls.untaxed_variant = await Variant.filter(product=cls.untaxed.id).first()

    async def _promotion(self, **vals):
        vals.setdefault("code", f"TX{uuid.uuid4().hex[:6].upper()}")
        vals.setdefault("name", "Tax Test Offer")
        vals.setdefault("trigger", "Coupon Code")
        vals.setdefault("state", "Active")
        return (await get_model("Promotion").create(**vals))[0]

    async def _order(self, *variants):
        SaleOrder = get_model("SaleOrder")
        order = (
            await SaleOrder.create(contact=self.contact.id, invoice_policy="Ordered Quantities")
        )[0]
        for variant in variants:
            await get_model("SaleOrderLine").create(
                order=order.id, display_type="Product", description="Good",
                product_variant=variant.id, quantity=1, unit_price=100.0,
            )
        return order

    async def _reread(self, order):
        return await get_model("SaleOrder").filter(id=order.id).first()


class TestACouponLowersTheTax(CouponTaxTestBase):
    async def test_tax_is_charged_on_what_is_paid(self):
        order = await self._order(self.taxed_variant)
        promotion = await self._promotion(discount_type="Percentage", discount_percentage=20.0)
        await order.action_apply_coupon(promotion.code)
        order = await self._reread(order)
        self.assertAlmostEqual(order.coupon_discount, 20.0, places=2)
        self.assertAlmostEqual(order.total_tax, 16.0, places=2)
        self.assertAlmostEqual(order.total, 96.0, places=2)
        breakdown = sum(row["amount"] for row in (order.tax_breakdown or []))
        self.assertAlmostEqual(breakdown, 16.0, places=2)

    async def test_a_fixed_coupon_is_spread_across_rates(self):
        order = await self._order(self.taxed_variant, self.untaxed_variant)
        promotion = await self._promotion(discount_type="Fixed Amount", discount_amount=50.0)
        await order.action_apply_coupon(promotion.code)
        order = await self._reread(order)
        # 25 off each line: VAT on the taxed line's remaining 75.
        self.assertAlmostEqual(order.total_tax, 15.0, places=2)
        self.assertAlmostEqual(order.total, 165.0, places=2)

    async def test_a_coupon_for_one_product_only_lowers_that_products_tax(self):
        order = await self._order(self.taxed_variant, self.untaxed_variant)
        promotion = await self._promotion(
            discount_type="Fixed Amount", discount_amount=50.0, applies_to="Specific Products",
            products=[["link", [self.untaxed.id]]],
        )
        await order.action_apply_coupon(promotion.code)
        order = await self._reread(order)
        self.assertAlmostEqual(order.total_tax, 20.0, places=2)
        self.assertAlmostEqual(order.total, 170.0, places=2)

    async def test_a_gift_card_is_a_payment_not_a_discount(self):
        order = await self._order(self.taxed_variant)
        await self.company.fetch_related("currency")
        card = (
            await get_model("GiftCard").create(
                code=f"GC{uuid.uuid4().hex[:8].upper()}", initial_balance=50.0,
                currency=self.company.currency.id, state="Active", company=self.company.id,
            )
        )[0]
        await order.action_apply_coupon(card.code)
        order = await self._reread(order)
        self.assertAlmostEqual(order.total_tax, 20.0, places=2)
        self.assertAlmostEqual(order.total, 120.0, places=2)
        self.assertAlmostEqual(order.amount_due, 70.0, places=2)


class TestTheInvoiceChargesTheSameTax(CouponTaxTestBase):
    async def test_one_discount_line_per_tax_set_and_the_same_tax(self):
        order = await self._order(self.taxed_variant, self.untaxed_variant)
        promotion = await self._promotion(discount_type="Fixed Amount", discount_amount=50.0)
        await order.action_apply_coupon(promotion.code)
        await order.action_confirm()
        order = await self._reread(order)
        with elevate():
            wizard = await get_model("CreateInvoiceWizard").new(
                {"order": order.id, "invoice_type": "Regular"}
            )
            await wizard.action_create_invoice()
        discount_lines = (
            await get_model("FinancialDocumentLine")
            .filter(promotion_discount_for=order.id)
            .prefetch_related("taxes", "financial_document")
            .all()
        )
        by_tax = {
            tuple(sorted(tax.id for tax in line.taxes or [])): line.subtotal for line in discount_lines
        }
        self.assertEqual(
            {key: round(value, 2) for key, value in by_tax.items()},
            {(self.vat20.id,): -25.0, (self.vat0.id,): -25.0},
        )
        invoice = await get_model("FinancialDocument").filter(
            id=discount_lines[0].financial_document_id
        ).first()
        self.assertAlmostEqual(invoice.total_tax, order.total_tax, places=2)
        self.assertAlmostEqual(invoice.total_amount, order.total, places=2)


class TestTheSharesSumToTheDiscount(TestCase):
    async def test_rounding_lands_on_the_total_exactly(self):
        shares = allocate_rounded({1: 10 / 3, 2: 10 / 3, 3: 10 / 3}, 10.0, 0.01)
        self.assertAlmostEqual(sum(shares.values()), 10.0, places=6)
        self.assertEqual(sorted(shares.values()), [3.33, 3.33, 3.34])

    async def test_no_discount_no_shares(self):
        self.assertEqual(allocate_rounded({}, 0.0, 0.01), {})
