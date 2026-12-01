# SPDX-License-Identifier: Apache-2.0
"""A confirmed order whose lines change keeps what confirmation recorded in step.

Coupons, gift cards and loyalty redemptions are taken only while quoting — they are part
of the agreed price or payment. But a confirmed order's lines stay open (a quantity grows,
a line is added), and the discount, the promotion usage log, the points earned and what
the gift cards paid are all measured on those lines. They used to be recorded once at
confirmation and never again, so a line added later changed the order's total while the
usage log and the customer's points still described the order as it was confirmed.
"""

import uuid
from datetime import date, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError

# The module, not the class: a TestCase imported by name is collected here and its tests run
# a second time.
from fullfinity.modules.promotions.tests import test_loyalty


class TestConfirmedOrderChanges(TestCase):
    _setup = test_loyalty.TestLoyaltyOnSalesOrders._setup
    _order = test_loyalty.TestLoyaltyOnSalesOrders._order
    _balance = test_loyalty.TestLoyaltyOnSalesOrders._balance

    async def _automatic(self, company_id, **overrides):
        vals = dict(
            code=f"AUTO-{uuid.uuid4().hex[:6]}",
            name="Ten off",
            trigger="Automatic",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=company_id,
        )
        vals.update(overrides)
        return await get_model("Promotion").create(**vals)

    async def _reread(self, order):
        return await get_model("SaleOrder").filter(id=order.id).first()

    async def _line(self, order):
        await order.fetch_related("lines")
        return next(line for line in order.lines if line.display_type == "Product")

    async def _usage(self, order):
        rows = await get_model("PromotionUsage").filter(order=order.id).all()
        return sorted((row.promotion_id, round(row.discount_amount, 2)) for row in rows)

    async def test_a_confirmed_order_keeps_the_promotion_it_was_confirmed_with(self):
        """The offer is part of the agreed price: it outlives the promotion ending, and its
        amount — and the usage log — follow the lines when they change."""
        _program, customer, variant = await self._setup()
        order = await self._order(customer, variant, qty=2)
        promotion = await self._automatic(order.company_id)
        order = await self._reread(order)
        self.assertAlmostEqual(order.automatic_discount, 20.0, places=2)
        await order.action_confirm()
        order = await self._reread(order)
        self.assertEqual(await self._usage(order), [(promotion.id, 20.0)])

        # Ended since: a quote would lose it, the confirmed order does not.
        await promotion.update(date_end=date.today() - timedelta(days=1))
        await (await self._line(order)).update(quantity=3)

        order = await self._reread(order)
        self.assertAlmostEqual(order.automatic_discount, 30.0, places=2)
        self.assertEqual(await self._usage(order), [(promotion.id, 30.0)])

    async def test_a_promotion_started_after_confirmation_does_not_join(self):
        _program, customer, variant = await self._setup()
        order = await self._order(customer, variant, qty=1)
        await order.action_confirm()
        await self._automatic(order.company_id)

        order = await self._reread(order)
        await (await self._line(order)).update(quantity=2)

        order = await self._reread(order)
        self.assertAlmostEqual(order.automatic_discount, 0.0, places=2)
        self.assertEqual(await self._usage(order), [])

    async def test_points_follow_the_confirmed_order_both_ways(self):
        program, customer, variant = await self._setup(points_per_unit=1.0)
        order = await self._order(customer, variant, qty=2)
        await order.action_confirm()
        self.assertAlmostEqual(await self._balance(customer, program), 200.0, places=2)

        order = await self._reread(order)
        await (await self._line(order)).update(quantity=3)
        self.assertAlmostEqual(await self._balance(customer, program), 300.0, places=2)

        order = await self._reread(order)
        await (await self._line(order)).update(quantity=1)
        self.assertAlmostEqual(await self._balance(customer, program), 100.0, places=2)

        # Cancelling still takes back exactly what the order holds.
        order = await self._reread(order)
        await order.action_cancel()
        self.assertAlmostEqual(await self._balance(customer, program), 0.0, places=2)

    async def test_a_gift_card_gets_back_what_a_shrunken_order_no_longer_needs(self):
        _program, customer, variant = await self._setup()
        order = await self._order(customer, variant, qty=2)       # 200.00, untaxed
        GiftCard = get_model("GiftCard")
        card = await GiftCard.create(
            code=await GiftCard.generate_unique_code(prefix="GIFT-"),
            initial_balance=500.0, state="Active", active=True, currency=order.currency_id,
        )
        await order.action_apply_coupon(card.code)
        await order.action_confirm()
        card = await GiftCard.filter(id=card.id).first()
        self.assertAlmostEqual(card.current_balance, 300.0, places=2)

        order = await self._reread(order)
        await (await self._line(order)).update(quantity=1)

        order = await self._reread(order)
        self.assertAlmostEqual(order.gift_card_amount, 100.0, places=2)
        self.assertAlmostEqual(order.amount_due, 0.0, places=2)
        card = await GiftCard.filter(id=card.id).first()
        self.assertAlmostEqual(card.current_balance, 400.0, places=2)
        # The spend is booked again at what the card now pays; the old payment is void.
        await order.fetch_related("applied_gift_cards", "applied_gift_cards__payment")
        (application,) = order.applied_gift_cards
        self.assertEqual(application.payment.state, "Posted")
        self.assertAlmostEqual(application.payment.total_amount, 100.0, places=2)
        payments = await get_model("Payment").filter(sale_order=order.id).all()
        self.assertEqual(
            sorted((p.state, round(p.total_amount, 2)) for p in payments),
            [("Cancelled", 200.0), ("Posted", 100.0)],
        )

    async def test_cancelling_clears_the_usage_and_reconfirming_records_it_once(self):
        _program, customer, variant = await self._setup()
        order = await self._order(customer, variant, qty=1)
        promotion = await self._automatic(order.company_id)
        await (await self._reread(order)).action_confirm()

        order = await self._reread(order)
        await order.action_cancel()
        self.assertEqual(await self._usage(order), [])

        order = await self._reread(order)
        await order.action_reset_draft()
        await (await self._reread(order)).action_confirm()
        self.assertEqual(await self._usage(order), [(promotion.id, 10.0)])

    async def test_codes_stay_quote_only(self):
        _program, customer, variant = await self._setup()
        order = await self._order(customer, variant, qty=1)
        coupon = await get_model("Promotion").create(
            code=f"LATE-{uuid.uuid4().hex[:6]}",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            company=order.company_id,
        )
        await order.action_confirm()
        order = await self._reread(order)
        with self.assertRaises(UserError):
            await order.action_apply_coupon(coupon.code)
        with self.assertRaises(UserError):
            await order.action_apply_coupon_wizard()
        with self.assertRaises(UserError):
            await order.action_redeem_loyalty_wizard()

    async def test_a_sales_user_changing_a_confirmed_order_resettles_it(self):
        """The seller may change the lines; the usage log and points follow on the system's
        authority, though the seller holds no write on the log itself."""
        program, customer, variant = await self._setup(points_per_unit=1.0)
        seller = await self.role_user("sales_user_group")
        order = await self._order(customer, variant, qty=2)
        await get_model("SaleOrder").filter(id=order.id).update(user=seller.id)
        promotion = await self._automatic(order.company_id)
        await (await self._reread(order)).action_confirm()

        line = await self._line(await self._reread(order))
        async with self.act_as_role("sales_user_group"):
            await get_model("SaleOrderLine").filter(id=line.id).update(quantity=4)

        order = await self._reread(order)
        self.assertEqual(await self._usage(order), [(promotion.id, 40.0)])
        self.assertAlmostEqual(await self._balance(customer, program), 360.0, places=2)
