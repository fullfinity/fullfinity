# SPDX-License-Identifier: Apache-2.0
"""A promotion's figures are in ITS currency; the order it meets is in its own.

The fixed discount, the cap, the minimum order and the earning threshold were compared with
an order's lines as bare numbers — so a 22 USD coupon took 22 EUR off a euro order, and a
110 USD minimum turned away a euro order already worth more than that. Each is now put into
the order's currency first, and what the order gave up is logged back in the promotion's.

The fixture's company trades in USD with 1 EUR = 1.10 USD, so 22 USD is 20 EUR and 110 USD
is 100 EUR.
"""

import uuid

from fullfinity.engine.base import get_model

from fullfinity.modules.sales.tests.test_sales import SalesTestBase


class TestPromotionCurrency(SalesTestBase):

    async def _euro_order(self, amount):
        """An untaxed order in EUR for `amount`, raised by the USD company."""
        pricelist = await get_model("Pricelist").create(
            name=f"EUR List {uuid.uuid4().hex[:6]}", currency=self.eur.id, company=self.company_a.id
        )
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "taxes": [], "quantity": 1, "unit_price": amount}],
            pricelist=pricelist,
        )
        return await get_model("SaleOrder").filter(id=order.id).first()

    async def _promotion(self, **vals):
        return await get_model("Promotion").create(
            code=f"CUR-{uuid.uuid4().hex[:6]}", state="Active", company=self.company_a, **vals
        )

    async def test_a_fixed_coupon_takes_its_value_in_the_orders_currency(self):
        coupon = await self._promotion(discount_type="Fixed Amount", discount_amount=22.0)
        order = await self._euro_order(100.0)
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.coupon_discount, 20.0, places=2)

    async def test_a_minimum_is_met_in_the_orders_currency(self):
        """105 EUR is over a 110 USD minimum (100 EUR) — compared unconverted, it was not."""
        await self._promotion(
            trigger="Automatic", discount_type="Percentage", discount_percentage=10.0,
            min_order_amount=110.0,
        )
        order = await self._euro_order(105.0)
        self.assertAlmostEqual(order.automatic_discount, 10.5, places=2)

    async def test_a_minimum_not_met_is_named_in_the_orders_currency(self):
        coupon = await self._promotion(
            discount_type="Percentage", discount_percentage=10.0, min_order_amount=220.0,
        )
        order = await self._euro_order(150.0)
        ok, message = await coupon.is_valid(order)
        self.assertFalse(ok)
        self.assertIn("200", message)

    async def test_a_cap_holds_in_the_orders_currency(self):
        """10% of 200 EUR is 20 EUR; an 11 USD cap holds it to 10 EUR."""
        await self._promotion(
            trigger="Automatic", discount_type="Percentage", discount_percentage=10.0,
            max_discount_amount=11.0,
        )
        order = await self._euro_order(200.0)
        self.assertAlmostEqual(order.automatic_discount, 10.0, places=2)

    async def test_the_usage_log_is_in_the_promotions_currency(self):
        """20 EUR given up on the order is 22 USD against the promotion's Discount Given."""
        coupon = await self._promotion(discount_type="Fixed Amount", discount_amount=22.0)
        order = await self._euro_order(100.0)
        await order.action_apply_coupon(coupon.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.action_confirm()
        usage = await get_model("PromotionUsage").filter(promotion=coupon.id, order=order.id).first()
        self.assertIsNotNone(usage)
        self.assertAlmostEqual(usage.discount_amount, 22.0, places=2)

    async def test_the_offer_reads_in_the_currency_of_the_document(self):
        coupon = await self._promotion(discount_type="Fixed Amount", discount_amount=22.0)
        order = await self._euro_order(100.0)
        offer = await coupon.offer_summary(order)
        self.assertIn("20", offer)
        self.assertNotIn("22", offer)

    async def test_an_earning_threshold_is_met_in_the_orders_currency(self):
        rule = await self._promotion(
            trigger="Earned by Ordering", discount_type="Percentage", discount_percentage=5.0,
            earned_when_order_over=110.0,
        )
        order = await self._euro_order(105.0)
        await order.action_confirm()
        issued = await get_model("IssuedCoupon").filter(issued_from=rule.id, source_order=order.id).first()
        self.assertIsNotNone(issued, "105 EUR is over 110 USD; the coupon should have been earned")

    async def test_with_no_rate_the_promotion_does_not_apply(self):
        """A figure with no rate to the order's currency has no amount here — never its face
        value under the order's symbol."""
        unrated = await get_model("Currency").create(name="XTS", symbol="¤", position="Before")
        await self._promotion(
            trigger="Automatic", discount_type="Fixed Amount", discount_amount=5.0,
            currency=unrated.id,
        )
        order = await self._euro_order(100.0)
        self.assertAlmostEqual(order.automatic_discount, 0.0, places=2)
