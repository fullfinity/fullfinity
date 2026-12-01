# SPDX-License-Identifier: Apache-2.0
"""Coupon, gift card and loyalty tests for the promotions module.

These cover the coupon/gift-card features that the promotions module adds onto
SaleOrder via __inherit__ (moved out of the base sales suite, which must stay
green without promotions installed). They reuse the sales fixtures.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError, as_company
from fullfinity.engine.context import env_ctx
from datetime import date, timedelta
import uuid

from fullfinity.modules.sales.tests.test_sales import SalesTestBase


class TestCouponDiscount(SalesTestBase):
    """Tests for discount coupon application and validation."""

    async def test_percentage_coupon_reduces_order_total(self):
        """Percentage coupon reduces order total by the correct amount."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"P20-{uuid.uuid4().hex[:6]}",
                        discount_type="Percentage",
            discount_percentage=20.0,
            state="Active",
            company=self.company_a,
        )
        # Untaxed on purpose: this pins the discount arithmetic, not the tax on top.
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "taxes": [], "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.coupon_discount, 20.0, places=2)
        self.assertAlmostEqual(order.total, 80.0, places=2)

    async def test_fixed_amount_coupon(self):
        """Fixed amount coupon subtracts the configured amount."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"F25-{uuid.uuid4().hex[:6]}",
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

    async def test_fixed_amount_coupon_clamped_to_order_value(self):
        """A fixed discount larger than the order is capped so the total never goes negative."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"BIG-{uuid.uuid4().hex[:6]}",
                        discount_type="Fixed Amount",
            discount_amount=500.0,
            state="Active",
            company=self.company_a,
        )
        # Untaxed on purpose: this pins the discount arithmetic, not the tax on top.
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "taxes": [], "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # Discount capped at the qualifying subtotal (100), not the full 500.
        self.assertAlmostEqual(order.coupon_discount, 100.0, places=2)
        self.assertAlmostEqual(order.total, 0.0, places=2)

    async def test_discount_coupon_rejected_on_empty_order(self):
        """A discount coupon cannot be applied to an order with no value to discount."""
        Promotion = get_model("Promotion")
        SaleOrder = get_model("SaleOrder")
        coupon = await Promotion.create(
            code=f"EMPTY-{uuid.uuid4().hex[:6]}",
                        discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )
        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company_a,
            pricelist=self.pricelist_usd,
        )
        with self.assertRaises(UserError):
            await order.action_apply_coupon(coupon.code)

    async def test_coupon_min_order_amount_not_met(self):
        """Coupon with min_order_amount > subtotal is rejected."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"MIN-{uuid.uuid4().hex[:6]}",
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
        Promotion = get_model("Promotion")
        PromotionUsage = get_model("PromotionUsage")
        coupon = await Promotion.create(
            code=f"LIM1-{uuid.uuid4().hex[:6]}",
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
        await PromotionUsage.create(
            promotion=coupon.id,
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
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"EXP-{uuid.uuid4().hex[:6]}",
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
        Promotion = get_model("Promotion")

        # Create a past confirmed order for the customer
        past_order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
            ]
        )
        await past_order.action_confirm()

        coupon = await Promotion.create(
            code=f"FIRST-{uuid.uuid4().hex[:6]}",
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
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"CAT-{uuid.uuid4().hex[:6]}",
                        discount_type="Percentage",
            discount_percentage=50.0,
            applies_to="Specific Categories",
            categories=[["link", [self.category_b.id]]],
            state="Active",
            company=self.company_a,
        )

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
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"BXGY-{uuid.uuid4().hex[:6]}",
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

    async def test_buy_x_get_y_hands_out_a_different_product(self):
        """"Buy two widgets, get a cheap item free" discounts only the reward line."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"BXGY2-{uuid.uuid4().hex[:6]}",
                        discount_type="Buy X Get Y",
            applies_to="Specific Products",
            products=[["link", [self.product_a.id]]],
            reward_scope="Specific Products",
            reward_products=[["link", [self.product_cheap.id]]],
            buy_quantity=2,
            get_quantity=1,
            get_discount_percentage=100.0,
            state="Active",
            company=self.company_a,
        )

        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0},
                {"product_variant": self.variant_cheap.id, "quantity": 1, "unit_price": 10.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # Only the cheap item is given away — the widgets that earned it are not discounted.
        self.assertAlmostEqual(order.coupon_discount, 10.0, places=2)

    async def test_buy_x_get_y_reward_needs_the_buy_side_met(self):
        """A reward line alone earns nothing until the buy quantity is on the order."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"BXGY3-{uuid.uuid4().hex[:6]}",
                        discount_type="Buy X Get Y",
            applies_to="Specific Products",
            products=[["link", [self.product_a.id]]],
            reward_scope="Specific Products",
            reward_products=[["link", [self.product_cheap.id]]],
            buy_quantity=2,
            get_quantity=1,
            get_discount_percentage=100.0,
            state="Active",
            company=self.company_a,
        )

        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
                {"product_variant": self.variant_cheap.id, "quantity": 1, "unit_price": 10.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.coupon_discount, 0.0, places=2)

    async def test_buy_x_get_y_reward_unit_leaves_the_buy_pool(self):
        """A unit handed out as the reward cannot also count towards buying it."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"BXGY4-{uuid.uuid4().hex[:6]}",
                        discount_type="Buy X Get Y",
            applies_to="All Products",
            reward_scope="Specific Products",
            reward_products=[["link", [self.product_cheap.id]]],
            buy_quantity=2,
            get_quantity=1,
            get_discount_percentage=100.0,
            state="Active",
            company=self.company_a,
        )

        # One widget + one cheap item: the cheap item is the only reward candidate,
        # and spending it leaves a single unit against a buy requirement of two.
        short = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
                {"product_variant": self.variant_cheap.id, "quantity": 1, "unit_price": 10.0},
            ]
        )
        await short.action_apply_coupon(coupon.code)
        short = await get_model("SaleOrder").filter(id=short.id).first()
        self.assertAlmostEqual(short.coupon_discount, 0.0, places=2)

        # A second widget covers the buy side without the reward unit.
        full = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0},
                {"product_variant": self.variant_cheap.id, "quantity": 1, "unit_price": 10.0},
            ]
        )
        await full.action_apply_coupon(coupon.code)
        full = await get_model("SaleOrder").filter(id=full.id).first()
        self.assertAlmostEqual(full.coupon_discount, 10.0, places=2)

    async def test_buy_x_get_y_counts_a_fractional_quantity(self):
        """A promotion on goods sold by weight: 2.5 kg is two and a half, not two."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"BXGYKG-{uuid.uuid4().hex[:6]}",
                        discount_type="Buy X Get Y",
            buy_quantity=2.0,
            get_quantity=0.5,
            get_discount_percentage=100.0,
            state="Active",
            company=self.company_a,
        )
        # 2.5 kg at 20/kg. One complete set (2 + 0.5) — which only exists if the half
        # counts; truncating the line to whole units left 2, short of the 2.5 a set needs.
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_cheap.id, "quantity": 2.5, "unit_price": 20.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.coupon_discount, 10.0, places=2)

    async def test_buy_x_get_y_reward_can_be_a_fraction(self):
        """The reward side is a quantity too — buy two, get a quarter of something else."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"BXGYFR-{uuid.uuid4().hex[:6]}",
                        discount_type="Buy X Get Y",
            applies_to="Specific Products",
            products=[["link", [self.product_a.id]]],
            reward_scope="Specific Products",
            reward_products=[["link", [self.product_cheap.id]]],
            buy_quantity=2.0,
            get_quantity=0.25,
            get_discount_percentage=100.0,
            state="Active",
            company=self.company_a,
        )

        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0},
                {"product_variant": self.variant_cheap.id, "quantity": 1, "unit_price": 40.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # One set earned; 0.25 of the reward line at 40 = 10.
        self.assertAlmostEqual(order.coupon_discount, 10.0, places=2)

    async def test_buy_x_get_y_rejects_a_zero_quantity(self):
        """A Buy X Get Y coupon with nothing on the get side is refused, not saved silently."""
        Promotion = get_model("Promotion")
        with self.assertRaises(ValidationError):
            await Promotion.create(
                code=f"BXGY0-{uuid.uuid4().hex[:6]}",
                                discount_type="Buy X Get Y",
                buy_quantity=2,
                get_quantity=0,
                state="Active",
                company=self.company_a,
            )

    async def test_specific_scope_with_nothing_chosen_is_refused(self):
        """A "Specific Products" scope with no products would discount nothing, silently."""
        Promotion = get_model("Promotion")
        with self.assertRaises(ValidationError):
            await Promotion.create(
                code=f"EMPTY-{uuid.uuid4().hex[:6]}",
                                discount_type="Percentage",
                discount_percentage=10.0,
                applies_to="Specific Products",
                state="Active",
                company=self.company_a,
            )

    async def test_buy_x_get_y_reward_scope_with_nothing_chosen_is_refused(self):
        """Likewise the reward side — a promotion that gives away nothing is not saved."""
        Promotion = get_model("Promotion")
        with self.assertRaises(ValidationError):
            await Promotion.create(
                code=f"EMPTYR-{uuid.uuid4().hex[:6]}",
                                discount_type="Buy X Get Y",
                buy_quantity=2,
                get_quantity=1,
                applies_to="All Products",
                reward_scope="Specific Products",
                state="Active",
                company=self.company_a,
            )

    async def test_coupon_applied_coupon_usage_recorded(self):
        """After confirm, a CouponUsage record is created."""
        Promotion = get_model("Promotion")
        PromotionUsage = get_model("PromotionUsage")
        coupon = await Promotion.create(
            code=f"USE-{uuid.uuid4().hex[:6]}",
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

        usages = await PromotionUsage.filter(promotion=coupon.id, order=order.id).all()
        self.assertGreater(len(usages), 0)

    async def test_coupon_usage_count_increments(self):
        """Coupon usage_count reflects number of usages."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"CNT-{uuid.uuid4().hex[:6]}",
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

        coupon = await Promotion.filter(id=coupon.id).first()
        self.assertGreaterEqual(coupon.usage_count, 1)

    async def test_remove_coupon_recalculates_total(self):
        """Removing a discount coupon recalculates the order total."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"REM-{uuid.uuid4().hex[:6]}",
                        discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )
        # Untaxed on purpose: this pins the discount arithmetic, not the tax on top.
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "taxes": [], "quantity": 1, "unit_price": 100.0},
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


class TestAutomaticPromotion(SalesTestBase):
    """A promotion applies itself: no code is entered anywhere."""

    async def _promotion(self, **overrides):
        Promotion = get_model("Promotion")
        vals = dict(
            code=f"AUTO-{uuid.uuid4().hex[:6]}",
                        trigger="Automatic",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )
        vals.update(overrides)
        return await Promotion.create(**vals)

    async def test_promotion_applies_with_nobody_entering_anything(self):
        """The order is discounted the moment it has qualifying lines."""
        await self._promotion(discount_percentage=10.0)
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.automatic_discount, 10.0, places=2)
        # And it reaches the total, not just its own field.
        self.assertAlmostEqual(order.total, order.subtotal + order.total_tax - 10.0, places=2)

    async def test_promotion_below_its_minimum_does_nothing(self):
        """A minimum order value gates the promotion without blocking the order."""
        await self._promotion(discount_percentage=10.0, min_order_amount=500.0)
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.automatic_discount, 0.0, places=2)

    async def test_promotion_outside_its_window_does_nothing(self):
        """A promotion that has ended stops discounting, without being touched."""
        yesterday = date.today() - timedelta(days=1)
        await self._promotion(discount_percentage=10.0, date_end=yesterday)
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.automatic_discount, 0.0, places=2)

    async def test_promotions_stack(self):
        """Two live promotions both apply — the order carries the sum."""
        await self._promotion(discount_percentage=10.0)
        await self._promotion(discount_type="Fixed Amount", discount_amount=25.0)
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.automatic_discount, 35.0, places=2)

    async def test_stacked_promotions_never_exceed_the_order(self):
        """A generous season cannot drive the discount past what there is to discount."""
        await self._promotion(discount_type="Fixed Amount", discount_amount=80.0)
        await self._promotion(discount_type="Fixed Amount", discount_amount=80.0)
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.automatic_discount, 100.0, places=2)

    async def test_promotion_cannot_be_redeemed_as_a_code(self):
        """Its code is a reference, not something to enter — entering it is refused."""
        promotion = await self._promotion()
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}]
        )
        with self.assertRaises(UserError):
            await order.action_apply_coupon(promotion.code)

    async def test_promotion_scoped_to_products_leaves_others_alone(self):
        """A promotion on one product line does not touch the rest of the order."""
        await self._promotion(
            discount_percentage=50.0,
            applies_to="Specific Products",
            products=[["link", [self.product_b.id]]],
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
                {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 200.0},
            ]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # 50% of the 200 line only.
        self.assertAlmostEqual(order.automatic_discount, 100.0, places=2)

    async def test_confirming_records_which_promotion_applied(self):
        """The total is explainable afterwards: each promotion leaves a usage row."""
        PromotionUsage = get_model("PromotionUsage")
        promotion = await self._promotion(discount_percentage=10.0)
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.action_confirm()

        usages = await PromotionUsage.filter(promotion=promotion.id, order=order.id).all()
        self.assertEqual(len(usages), 1)
        self.assertAlmostEqual(usages[0].discount_amount, 10.0, places=2)


class TestPromotionLineAttribution(SalesTestBase):
    """A document discount has to be attributable to the lines it came off."""

    async def _lines(self, order):
        SaleOrderLine = get_model("SaleOrderLine")
        return await SaleOrderLine.filter(order=order.id).order_by("id ASC").all()

    async def test_free_line_is_marked_and_the_others_are_not(self):
        """Buy one get one: the line that is free says so; the line that earned it doesn't."""
        Promotion = get_model("Promotion")
        promotion = await Promotion.create(
            code=f"BOGO-{uuid.uuid4().hex[:6]}",
            name="Buy one get one",
                        trigger="Automatic",
            discount_type="Buy X Get Y",
            applies_to="Specific Products",
            products=[["link", [self.product_a.id]]],
            reward_scope="Specific Products",
            reward_products=[["link", [self.product_cheap.id]]],
            buy_quantity=1,
            get_quantity=1,
            get_discount_percentage=100.0,
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
                {"product_variant": self.variant_cheap.id, "quantity": 1, "unit_price": 10.0},
            ]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.automatic_discount, 10.0, places=2)

        earned, free = await self._lines(order)
        self.assertIsNone(earned.promotion_summary, "the line that earned the reward was marked")
        self.assertIsNotNone(free.promotion_summary, "the free line was left unmarked")
        self.assertEqual(free.promotion_summary["status"], "Free")
        self.assertEqual(free.promotion_summary["rows"][0]["label"], promotion.name)
        # Money reads as money — the currency's symbol, on its own side, at its own
        # number of decimals. Not "10.0", and not a code stuck on the end.
        self.assertEqual(free.promotion_summary["rows"][0]["value"], "$10.00")

    async def test_percentage_promotion_is_split_across_the_lines_it_covers(self):
        """An order-level percentage is charged back to each line in proportion."""
        Promotion = get_model("Promotion")
        await Promotion.create(
            code=f"PCT-{uuid.uuid4().hex[:6]}",
            name="Ten percent",
                        trigger="Automatic",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
                {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 300.0},
            ]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.automatic_discount, 40.0, places=2)

        small, large = await self._lines(order)
        self.assertEqual(small.promotion_summary["rows"][0]["value"], "$10.00")
        self.assertEqual(large.promotion_summary["rows"][0]["value"], "$30.00")
        self.assertEqual(small.promotion_summary["status"], "Discounted")

    async def test_a_scoped_promotion_marks_only_the_lines_in_scope(self):
        """The line outside the promotion's scope carries no indicator at all."""
        Promotion = get_model("Promotion")
        await Promotion.create(
            code=f"SCOPE-{uuid.uuid4().hex[:6]}",
            name="Gadgets only",
                        trigger="Automatic",
            discount_type="Percentage",
            discount_percentage=50.0,
            applies_to="Specific Products",
            products=[["link", [self.product_b.id]]],
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
                {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 200.0},
            ]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        out_of_scope, in_scope = await self._lines(order)
        self.assertIsNone(out_of_scope.promotion_summary)
        self.assertEqual(in_scope.promotion_summary["rows"][0]["value"], "$100.00")

    async def test_a_code_coupon_marks_its_lines_too(self):
        """The same attribution applies to a coupon someone entered — not just promotions."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"CODE-{uuid.uuid4().hex[:6]}",
            name="Twenty off gadgets",
                        discount_type="Percentage",
            discount_percentage=20.0,
            applies_to="Specific Products",
            products=[["link", [self.product_b.id]]],
            state="Active",
            company=self.company_a,
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0},
                {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 200.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()

        untouched, discounted = await self._lines(order)
        self.assertIsNone(untouched.promotion_summary)
        self.assertEqual(discounted.promotion_summary["rows"][0]["value"], "$40.00")

    async def test_an_order_with_no_promotion_marks_nothing(self):
        """No discount, no indicator — the column stays empty on an ordinary order."""
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}]
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        for line in await self._lines(order):
            self.assertIsNone(line.promotion_summary)


class TestEarningScope(SalesTestBase):
    """What has to be BOUGHT to earn a coupon, not just how much was spent."""

    async def _rule(self, **overrides):
        Promotion = get_model("Promotion")
        vals = dict(
            code=f"SCOPE-{uuid.uuid4().hex[:6]}",
            name="Spend on a category",
            trigger="Earned by Ordering",
            earned_when_order_over=150.0,
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )
        vals.update(overrides)
        return await Promotion.create(**vals)

    async def test_only_the_counting_products_reach_the_threshold(self):
        """"Spend 150 on gadgets" is not "spend 150"."""
        IssuedCoupon = get_model("IssuedCoupon")
        rule = await self._rule(
            earned_when_applies_to="Specific Products",
            earned_products=[["link", [self.product_b.id]]],
        )
        # 500 of the WRONG product: plenty of money, none of it counting.
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 5, "unit_price": 100.0}]
        )
        await order.action_confirm()
        self.assertEqual(await IssuedCoupon.filter(issued_from=rule.id).count(), 0)

    async def test_the_threshold_is_met_by_the_counting_products(self):
        IssuedCoupon = get_model("IssuedCoupon")
        rule = await self._rule(
            earned_when_applies_to="Specific Products",
            earned_products=[["link", [self.product_b.id]]],
        )
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 20.0},
                {"product_variant": self.variant_b.id, "quantity": 1, "unit_price": 200.0},
            ]
        )
        await order.action_confirm()
        self.assertEqual(await IssuedCoupon.filter(issued_from=rule.id).count(), 1)

    async def test_the_earned_coupon_is_printed_on_the_order(self):
        """The customer has to be told, or the code expires unused.

        Renders the actual document rather than checking the data method: the data being
        right and the template printing it are two different things, and only the second
        is what the customer ever sees.
        """
        from fullfinity.engine.reports import generate_pdf_bytes

        rule = await self._rule(earned_when_applies_to="Any Products")
        await rule.update(terms_conditions="<p>One per customer.</p>")
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 2, "unit_price": 100.0}]
        )
        await order.action_confirm()

        IssuedCoupon = get_model("IssuedCoupon")
        coupon = await IssuedCoupon.filter(source_order=order.id).first()
        self.assertIsNotNone(coupon, "the order earned no coupon")

        # Only now: a report reads the ACTING user for letterhead, company and language,
        # and tests run with no current user — which a real request never does. Set after
        # the fixtures, because acting as someone also seeds a company selection.
        self.act_as(await self.ensure_admin_user())

        ReportAction = get_model("ReportAction")
        action = await ReportAction.filter(identifier="sale_order_print").first()
        self.assertIsNotNone(action, "the sales order report action is missing")

        with as_company(self.company_a.id):
            content, _filename, _media_type = await generate_pdf_bytes(
                report_id=action.id, model="SaleOrder", instance_ids=[order.id], force_html=True
            )
        html = content.decode("utf-8") if isinstance(content, bytes) else str(content)

        self.assertIn(coupon.code, html, "the printed order does not show the coupon code")
        self.assertIn("10% off", html, "the printed order does not say what the coupon gives")
        self.assertIn("One per customer", html, "the terms did not travel with the coupon")


class TestReturnRevokesEarnedCoupons(SalesTestBase):
    """A reward for a purchase that was sent back is money given away for nothing."""

    async def _rule(self):
        Promotion = get_model("Promotion")
        return await Promotion.create(
            code=f"RET-{uuid.uuid4().hex[:6]}",
            name="Spend 300, earn 10% off",
            trigger="Earned by Ordering",
            earned_when_order_over=300.0,
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )

    async def _untracked_variant(self):
        """A product whose delivery is a number, not a transfer.

        The shared `variant_a` is stock-tracked once `inventory` is installed, and
        `qty_delivered` is then owned by the transfers — so setting it raises. This test
        is about revoking a coupon when goods come back, not about stock, so it uses a
        product that can be marked delivered directly. (Scoped to `--module promotions`
        the guard is not even loaded, which is why this passed there and failed in the
        full suite.)
        """
        Product = get_model("Product")
        product = await Product.create(
            name=f"Return Widget {uuid.uuid4().hex[:6]}",
            sale_price=100.0,
            sale_allowed=True,
            track_inventory=False,
        )
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _order_and_coupon(self, qty, unit_price):
        IssuedCoupon = get_model("IssuedCoupon")
        rule = await self._rule()
        variant = await self._untracked_variant()
        order = await self._create_order_with_lines(
            [{"product_variant": variant.id, "quantity": qty, "unit_price": unit_price}]
        )
        await order.action_confirm()
        # Goods have to have gone out before they can come back.
        await order.fetch_related("lines")
        for line in order.lines or []:
            if line.display_type == "Product":
                await line.update(qty_delivered=qty)
        coupon = await IssuedCoupon.filter(source_order=order.id).first()
        return rule, order, coupon

    async def _return_all(self, order, qty, unit_price):
        SaleReturn = get_model("SaleReturn")
        await order.fetch_related("lines")
        line = [l for l in order.lines if l.display_type == "Product"][0]
        sale_return = await SaleReturn.create(sale_order=order.id, company=self.company_a)
        await get_model("SaleReturnLine").create(
            sale_return=sale_return.id,
            sale_order_line=line.id,
            # The order line's own variant — the shared `variant_a` is a different
            # product, so returning it returned something the order never carried.
            product_variant=line.product_variant_id,
            quantity=qty,
            unit_price=unit_price,
        )
        await sale_return.action_confirm()
        return sale_return

    async def test_returning_everything_revokes_the_unused_coupon(self):
        IssuedCoupon = get_model("IssuedCoupon")
        _rule, order, coupon = await self._order_and_coupon(qty=4, unit_price=100.0)
        self.assertIsNotNone(coupon, "the order earned no coupon")

        await self._return_all(order, qty=4, unit_price=100.0)

        coupon = await IssuedCoupon.filter(id=coupon.id).first()
        self.assertIsNotNone(coupon.revoked_on, "the coupon survived the goods going back")
        self.assertEqual(coupon.status, "Revoked")

    async def test_a_partial_return_that_still_clears_the_bar_keeps_it(self):
        """Spent 800 against a 300 threshold, sent back 100 — the reward stands."""
        IssuedCoupon = get_model("IssuedCoupon")
        _rule, order, coupon = await self._order_and_coupon(qty=8, unit_price=100.0)
        await self._return_all(order, qty=1, unit_price=100.0)

        coupon = await IssuedCoupon.filter(id=coupon.id).first()
        self.assertIsNone(coupon.revoked_on, "a reward they still qualify for was withdrawn")

    async def test_a_coupon_already_spent_is_left_alone(self):
        """Clawing back a discount already given is a debt, not a revocation."""
        IssuedCoupon = get_model("IssuedCoupon")
        _rule, order, coupon = await self._order_and_coupon(qty=4, unit_price=100.0)

        spender = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}]
        )
        await spender.action_apply_coupon(coupon.code)
        await spender.action_confirm()

        await self._return_all(order, qty=4, unit_price=100.0)

        coupon = await IssuedCoupon.filter(id=coupon.id).first()
        self.assertIsNone(coupon.revoked_on)
        self.assertEqual(coupon.status, "Used")


class TestPromotionIdentity(SalesTestBase):
    """What a promotion is called on screen depends on what kind it is."""

    async def test_a_coupon_is_known_by_its_code(self):
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code="SUMMER-ID", name="Summer campaign", trigger="Coupon Code",
            discount_type="Percentage", discount_percentage=10.0,
            state="Active", company=self.company_a,
        )
        self.assertEqual(coupon.display_label, "SUMMER-ID")

    async def test_a_promotion_is_known_by_its_name(self):
        """Not its reference — that is a handle for reports, and nobody types it."""
        Promotion = get_model("Promotion")
        promotion = await Promotion.create(
            code="EARN-REF", name="Spend 500, earn 10% off", trigger="Automatic",
            discount_type="Percentage", discount_percentage=10.0,
            state="Active", company=self.company_a,
        )
        self.assertEqual(promotion.display_label, "Spend 500, earn 10% off")

    async def test_an_unnamed_promotion_falls_back_to_its_reference(self):
        Promotion = get_model("Promotion")
        promotion = await Promotion.create(
            code="NO-NAME-YET", trigger="Automatic",
            discount_type="Percentage", discount_percentage=10.0,
            state="Active", company=self.company_a,
        )
        self.assertEqual(promotion.display_label, "NO-NAME-YET")


class TestBulkCoupons(SalesTestBase):
    """A mailing needs many codes; support needs one. Same mechanism."""

    async def _rule(self):
        Promotion = get_model("Promotion")
        return await Promotion.create(
            code=f"BULK-{uuid.uuid4().hex[:6]}",
            name="Mailing discount",
            trigger="Earned by Ordering",
            earned_when_order_over=0.0,
            discount_type="Percentage",
            discount_percentage=15.0,
            state="Active",
            company=self.company_a,
        )

    async def test_a_batch_of_unassigned_codes_is_generated(self):
        IssuedCoupon = get_model("IssuedCoupon")
        Wizard = get_model("IssueCouponWizard")
        rule = await self._rule()

        wizard = await Wizard.new({"promotion": rule.id, "quantity": 25})
        await wizard.action_confirm()

        issued = await IssuedCoupon.filter(issued_from=rule.id).all()
        self.assertEqual(len(issued), 25)
        self.assertEqual(len({c.code for c in issued}), 25, "codes are not distinct")
        self.assertTrue(all(c.contact_id is None for c in issued), "a batch has no holder")

    async def test_issue_form_lets_the_customer_be_left_empty(self):
        """The Issue Coupon form used to mark Customer required while its hint said
        "leave empty to generate unassigned codes" — the form refused the batch case."""
        IssuedCoupon = get_model("IssuedCoupon")
        Wizard = get_model("IssueCouponWizard")
        view = await get_model("UiView").filter(identifier="issue_coupon_wizard_form_view").first()

        def nodes(arch):
            for node in arch if isinstance(arch, list) else [arch]:
                if isinstance(node, dict):
                    yield node
                    yield from nodes(node.get("content") or [])

        contact_nodes = [n for n in nodes(view.arch) if n.get("type") == "field" and n.get("name") == "contact"]
        self.assertEqual(len(contact_nodes), 1)
        self.assertFalse((contact_nodes[0].get("properties") or {}).get("required"))

        rule = await self._rule()
        wizard = await Wizard.new({"promotion": rule.id, "quantity": 1})
        result = await wizard.action_confirm()
        issued = await IssuedCoupon.filter(issued_from=rule.id).all()
        self.assertEqual(len(issued), 1)
        self.assertIsNone(issued[0].contact_id)
        self.assertIn(issued[0].code, result["message"])

    async def test_a_batch_cannot_be_pinned_to_one_customer(self):
        """Twenty-five codes all belonging to one person is a configuration mistake."""
        Wizard = get_model("IssueCouponWizard")
        rule = await self._rule()
        wizard = await Wizard.new(
            {"promotion": rule.id, "contact": self.customer.id, "quantity": 25}
        )
        with self.assertRaises(UserError):
            await wizard.action_confirm()


class TestPromotionRepricing(SalesTestBase):
    """A promotion changing must re-price the quotes it affects."""

    async def _promotion(self, **overrides):
        Promotion = get_model("Promotion")
        vals = dict(
            code=f"REPRICE-{uuid.uuid4().hex[:6]}",
            name="Repricing test",
            trigger="Automatic",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Draft",
            company=self.company_a,
        )
        vals.update(overrides)
        return await Promotion.create(**vals)

    async def _quote(self):
        return await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": 100.0}]
        )

    async def test_activating_a_promotion_reprices_open_quotes(self):
        """A quote written before the promotion went live still gets it."""
        promotion = await self._promotion(state="Draft")
        quote = await self._quote()
        quote = await get_model("SaleOrder").filter(id=quote.id).first()
        self.assertAlmostEqual(quote.automatic_discount, 0.0, places=2)

        await promotion.update(state="Active")

        quote = await get_model("SaleOrder").filter(id=quote.id).first()
        self.assertAlmostEqual(quote.automatic_discount, 10.0, places=2)

    async def test_creating_an_active_promotion_reprices_open_quotes(self):
        """A promotion CREATED live (the default state) applies to existing quotes, and
        their stored total moves with it. It used to leave them at a stored discount of 0
        and the full total, while the form showed the promotion's amount above that total."""
        quote = await self._quote()
        quote = await get_model("SaleOrder").filter(id=quote.id).first()
        before = quote.total
        self.assertAlmostEqual(quote.automatic_discount, 0.0, places=2)

        promotion = await self._promotion(state="Active")

        quote = await get_model("SaleOrder").filter(id=quote.id).first()
        self.assertAlmostEqual(quote.automatic_discount, 10.0, places=2)
        self.assertLess(quote.total, before, "the stored total did not take the discount off")

        await promotion.delete()
        quote = await get_model("SaleOrder").filter(id=quote.id).first()
        self.assertAlmostEqual(quote.automatic_discount, 0.0, places=2)
        self.assertAlmostEqual(quote.total, before, places=2)

    async def test_retiring_a_promotion_stops_discounting_open_quotes(self):
        """The expensive direction: an ended promotion must stop taking money off."""
        promotion = await self._promotion(state="Active")
        quote = await self._quote()
        quote = await get_model("SaleOrder").filter(id=quote.id).first()
        self.assertAlmostEqual(quote.automatic_discount, 10.0, places=2)

        await promotion.update(state="Cancelled")

        quote = await get_model("SaleOrder").filter(id=quote.id).first()
        self.assertAlmostEqual(quote.automatic_discount, 0.0, places=2)

    async def test_the_order_total_follows_the_repriced_discount(self):
        """The discount cascading is only useful if the total moves with it."""
        promotion = await self._promotion(state="Active")
        quote = await self._quote()
        quote = await get_model("SaleOrder").filter(id=quote.id).first()
        before = quote.total

        await promotion.update(discount_percentage=50.0)

        quote = await get_model("SaleOrder").filter(id=quote.id).first()
        self.assertAlmostEqual(quote.automatic_discount, 50.0, places=2)
        self.assertLess(quote.total, before, "the total kept the old discount")


class TestEarnedCoupons(SalesTestBase):
    """Confirming an order issues the coupon it earned, for use next time."""

    async def _rule(self, **overrides):
        """An "earn a coupon" rule — one record: the threshold and the reward."""
        Promotion = get_model("Promotion")
        vals = dict(
            code=f"EARN-{uuid.uuid4().hex[:6]}",
            name="Spend and save",
            trigger="Earned by Ordering",
            earned_when_order_over=200.0,
            issued_validity_days=30,
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )
        vals.update(overrides)
        rule = await Promotion.create(**vals)
        return rule, rule

    async def _order(self, unit_price):
        return await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "quantity": 1, "unit_price": unit_price}]
        )

    async def test_confirming_a_qualifying_order_issues_a_coupon(self):
        """The customer walks away with a code they didn't have before."""
        IssuedCoupon = get_model("IssuedCoupon")
        rule, reward = await self._rule()
        order = await self._order(500.0)
        await order.action_confirm()

        issued = await IssuedCoupon.filter(issued_from=rule.id, source_order=order.id).all()
        self.assertEqual(len(issued), 1)
        coupon = issued[0]
        self.assertTrue(coupon.code, "the issued coupon has no code")
        self.assertEqual(coupon.promotion_id, reward.id, "it does not grant the reward")
        self.assertEqual(coupon.contact_id, order.contact_id, "it was not issued to the buyer")
        self.assertIsNone(coupon.used_on)
        self.assertEqual(coupon.status, "Unused")

    async def test_an_order_below_the_threshold_earns_nothing(self):
        IssuedCoupon = get_model("IssuedCoupon")
        rule, _ = await self._rule(earned_when_order_over=1000.0)
        order = await self._order(100.0)
        await order.action_confirm()
        self.assertEqual(await IssuedCoupon.filter(issued_from=rule.id).count(), 0)

    async def test_an_earning_rule_does_not_discount_the_order_that_earned_it(self):
        """The reward is for next time — this order pays full price."""
        rule, _ = await self._rule()
        order = await self._order(500.0)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.automatic_discount, 0.0, places=2)

    async def test_re_confirming_does_not_issue_a_second_coupon(self):
        """Issuing is keyed on (rule, order), so the customer cannot farm codes."""
        IssuedCoupon = get_model("IssuedCoupon")
        rule, _ = await self._rule()
        order = await self._order(500.0)
        await order.action_confirm()
        await order._issue_earned_coupons()
        await order._issue_earned_coupons()
        self.assertEqual(await IssuedCoupon.filter(issued_from=rule.id, source_order=order.id).count(), 1)

    async def test_an_issued_coupon_can_be_redeemed_and_is_then_spent(self):
        """It discounts the next order, and only that one."""
        IssuedCoupon = get_model("IssuedCoupon")
        rule, reward = await self._rule()
        earner = await self._order(500.0)
        await earner.action_confirm()
        coupon = await IssuedCoupon.filter(issued_from=rule.id).first()

        nxt = await self._order(200.0)
        await nxt.action_apply_coupon(coupon.code)
        nxt = await get_model("SaleOrder").filter(id=nxt.id).first()
        self.assertAlmostEqual(nxt.coupon_discount, 20.0, places=2)

        # Not spent until the order is real.
        coupon = await IssuedCoupon.filter(id=coupon.id).first()
        self.assertIsNone(coupon.used_on, "the coupon was burned before the order confirmed")

        await nxt.action_confirm()
        coupon = await IssuedCoupon.filter(id=coupon.id).first()
        self.assertIsNotNone(coupon.used_on)
        self.assertEqual(coupon.status, "Used")

    async def test_a_spent_coupon_cannot_be_used_again(self):
        IssuedCoupon = get_model("IssuedCoupon")
        rule, _ = await self._rule()
        earner = await self._order(500.0)
        await earner.action_confirm()
        coupon = await IssuedCoupon.filter(issued_from=rule.id).first()

        first = await self._order(200.0)
        await first.action_apply_coupon(coupon.code)
        await first.action_confirm()

        second = await self._order(200.0)
        with self.assertRaises(UserError):
            await second.action_apply_coupon(coupon.code)


    async def test_a_rule_with_no_threshold_never_issues_on_its_own(self):
        """A blank threshold means hand-issued only — not "every order qualifies".

        Read the other way round, a half-configured rule would mail a coupon to every
        customer who ever ordered.
        """
        IssuedCoupon = get_model("IssuedCoupon")
        rule, _ = await self._rule(earned_when_order_over=0.0)
        order = await self._order(500.0)
        await order.action_confirm()
        self.assertEqual(await IssuedCoupon.filter(issued_from=rule.id).count(), 0)

    async def test_a_coupon_can_be_issued_to_one_customer_by_hand(self):
        """The support case: give this customer a code, no order required."""
        IssuedCoupon = get_model("IssuedCoupon")
        Wizard = get_model("IssueCouponWizard")
        rule, _ = await self._rule(earned_when_order_over=0.0)

        wizard = await Wizard.new({"promotion": rule.id, "contact": self.customer.id})
        await wizard.action_confirm()

        issued = await IssuedCoupon.filter(issued_from=rule.id).all()
        self.assertEqual(len(issued), 1)
        coupon = issued[0]
        self.assertEqual(coupon.contact_id, self.customer.id)
        self.assertIsNone(coupon.source_order_id, "a hand-issued coupon has no earning order")
        self.assertEqual(coupon.status, "Unused")

    async def test_a_hand_issued_coupon_redeems_like_any_other(self):
        """One kind of issued coupon, however it came about."""
        IssuedCoupon = get_model("IssuedCoupon")
        Wizard = get_model("IssueCouponWizard")
        rule, _ = await self._rule(earned_when_order_over=0.0)
        wizard = await Wizard.new({"promotion": rule.id, "contact": self.customer.id})
        await wizard.action_confirm()
        coupon = await IssuedCoupon.filter(issued_from=rule.id).first()

        order = await self._order(200.0)
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.coupon_discount, 20.0, places=2)


class TestGiftCards(SalesTestBase):
    """Tests for gift card coupon lifecycle."""

    async def test_gift_card_balance_computed_from_transactions(self):
        """current_balance is initial_balance + sum(transactions.amount)."""
        GiftCard = get_model("GiftCard")
        GiftCardTransaction = get_model("GiftCardTransaction")

        gc = await GiftCard.create(
            code=f"GC-{uuid.uuid4().hex[:6]}",
            initial_balance=100.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        await GiftCardTransaction.create(
            gift_card=gc.id,
            transaction_type="Usage",
            amount=-30.0,
            company=self.company_a.id,
        )
        gc = await GiftCard.filter(id=gc.id).first()
        self.assertAlmostEqual(gc.current_balance, 70.0, places=2)

    async def test_gift_card_applied_reduces_amount_due(self):
        """Applying a gift card reduces amount_due on the order."""
        GiftCard = get_model("GiftCard")

        gc = await GiftCard.create(
            code=f"GCA-{uuid.uuid4().hex[:6]}",
            initial_balance=50.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        # Untaxed on purpose: this pins the discount arithmetic, not the tax on top.
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "taxes": [], "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(gc.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        # gift_card_amount = 50 (balance), amount_due = 100 - 50 = 50
        self.assertAlmostEqual(order.gift_card_amount, 50.0, places=2)
        self.assertAlmostEqual(order.amount_due, 50.0, places=2)

    async def test_gift_card_balance_depleted_state(self):
        """Gift card with zero balance transitions to Depleted state."""
        GiftCard = get_model("GiftCard")
        GiftCardTransaction = get_model("GiftCardTransaction")

        gc = await GiftCard.create(
            code=f"GCD-{uuid.uuid4().hex[:6]}",
            initial_balance=25.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        await GiftCardTransaction.create(
            gift_card=gc.id,
            transaction_type="Usage",
            amount=-25.0,
            company=self.company_a.id,
        )
        gc = await GiftCard.filter(id=gc.id).first()
        self.assertAlmostEqual(gc.current_balance, 0.0, places=2)
        self.assertEqual(gc.state, "Depleted")

    async def test_gift_card_reloaded_reactivates(self):
        """Reloading a depleted gift card restores Active state."""
        GiftCard = get_model("GiftCard")
        GiftCardTransaction = get_model("GiftCardTransaction")

        gc = await GiftCard.create(
            code=f"GCR-{uuid.uuid4().hex[:6]}",
            initial_balance=10.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        # Deplete
        await GiftCardTransaction.create(
            gift_card=gc.id,
            transaction_type="Usage",
            amount=-10.0,
            company=self.company_a.id,
        )
        gc = await GiftCard.filter(id=gc.id).first()
        self.assertEqual(gc.state, "Depleted")

        # Reload
        await GiftCard.reload_balance([gc], amount=50.0, description="Reload test")
        gc = await GiftCard.filter(id=gc.id).first()
        self.assertEqual(gc.state, "Active")
        self.assertAlmostEqual(gc.current_balance, 50.0, places=2)

    async def test_gift_card_generated_from_product_line(self):
        """Confirming an order with a gift card product generates a gift card coupon."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        GiftCard = get_model("GiftCard")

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
        generated = await GiftCard.filter(source_order=order.id).all()
        self.assertGreater(len(generated), 0)
        self.assertEqual(generated[0].initial_balance, generated[0].current_balance)
        self.assertAlmostEqual(generated[0].initial_balance, 50.0, places=2)

    async def test_multiple_gift_cards_applied(self):
        """Multiple gift cards can be applied and their amounts sum."""
        GiftCard = get_model("GiftCard")

        gc1 = await GiftCard.create(
            code=f"MGC1-{uuid.uuid4().hex[:6]}",
            initial_balance=30.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        gc2 = await GiftCard.create(
            code=f"MGC2-{uuid.uuid4().hex[:6]}",
            initial_balance=40.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )

        # Untaxed on purpose: this pins the discount arithmetic, not the tax on top.
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "taxes": [], "quantity": 1, "unit_price": 100.0},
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
        GiftCard = get_model("GiftCard")

        gc = await GiftCard.create(
            code=f"GCBIG-{uuid.uuid4().hex[:6]}",
            initial_balance=500.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        # Untaxed on purpose: this pins the discount arithmetic, not the tax on top.
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "taxes": [], "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(gc.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()

        # Gift card amount should be capped at order total (100), not 500
        self.assertLessEqual(order.gift_card_amount, 100.0)
        self.assertAlmostEqual(order.amount_due, 0.0, places=2)


class TestCouponOrderTotals(SalesTestBase):
    """Coupon application reduces the order total."""

    async def test_global_percentage_discount_reduces_total(self):
        """Applying a percentage coupon discount reduces the order total."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"PCT10-{uuid.uuid4().hex[:6]}",
            name="10% off",
                        discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )

        # Untaxed on purpose: this pins the discount arithmetic, not the tax on top.
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "taxes": [], "quantity": 1, "unit_price": 200.0},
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
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"FIX15-{uuid.uuid4().hex[:6]}",
            name="$15 off",
                        discount_type="Fixed Amount",
            discount_amount=15.0,
            state="Active",
            company=self.company_a,
        )

        # Untaxed on purpose: this pins the discount arithmetic, not the tax on top.
        order = await self._create_order_with_lines(
            [
                {"product_variant": self.variant_a.id, "taxes": [], "quantity": 1, "unit_price": 100.0},
            ]
        )
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.coupon_discount, 15.0, places=2)
        # total = 100 - 15 = 85
        self.assertAlmostEqual(order.total, 85.0, places=2)


class TestCouponMultiCompany(SalesTestBase):
    """Coupons and gift cards are scoped to company."""

    async def test_coupon_scoped_to_company(self):
        """Coupons created for company A can be queried by company."""
        Promotion = get_model("Promotion")
        coupon_a = await Promotion.create(
            code=f"MCA-{uuid.uuid4().hex[:6]}",
                        discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_a,
        )
        coupon_b = await Promotion.create(
            code=f"MCB-{uuid.uuid4().hex[:6]}",
                        discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=self.company_b,
        )
        coupons_a = await Promotion.filter(company=self.company_a.id).all()
        coupon_a_ids = [c.id for c in coupons_a]
        self.assertIn(coupon_a.id, coupon_a_ids)
        self.assertNotIn(coupon_b.id, coupon_a_ids)

    async def test_gift_card_scoped_to_company(self):
        """Gift cards are scoped to company."""
        GiftCard = get_model("GiftCard")
        gc_a = await GiftCard.create(
            code=f"GCMA-{uuid.uuid4().hex[:6]}",
            initial_balance=100.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        )
        gc_b = await GiftCard.create(
            code=f"GCMB-{uuid.uuid4().hex[:6]}",
            initial_balance=100.0,
            currency=self.usd.id,
            state="Active",
            company=self.company_b,
        )
        gcs_a = await GiftCard.filter(company=self.company_a.id).all()
        gc_a_ids = [c.id for c in gcs_a]
        self.assertIn(gc_a.id, gc_a_ids)
        self.assertNotIn(gc_b.id, gc_a_ids)


class TestCouponMultiCurrency(SalesTestBase):
    """Coupon discount computed in the order currency."""

    async def test_coupon_discount_computed_in_order_currency(self):
        """Coupon discount is computed in the order's currency."""
        Promotion = get_model("Promotion")
        coupon = await Promotion.create(
            code=f"EURCP-{uuid.uuid4().hex[:6]}",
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
