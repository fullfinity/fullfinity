# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A subscription product's price per billing period (#269).

A line takes its product's price for its subscription's period unless its price was set for it;
a change of billing period reprices every line that follows its product, and refuses — naming
them — the lines it cannot price. Also the `data` fixture for ledger entry 7
(`price_products_per_period`).

Run with:
    ./fullfinity-server -c config.yaml test --module subscriptions -k test_period_prices
"""

import uuid

from fullfinity.engine.base import UserError, get_model
from fullfinity.enterprise.subscriptions.migrations import price_products_per_period
from fullfinity.enterprise.subscriptions.tests.test_change_plan import ChangePlanBase


class PeriodPriceBase(ChangePlanBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        u = uuid.uuid4().hex[:6]
        Product = get_model("Product")
        support = await Product.create(name="Priority Support", default_code=f"SUP-{u}",
                                       category=cls.category.id, sale_price=999.0,
                                       sale_allowed=True, is_subscription=True)
        await support.update(sale_taxes=[["set", [cls.tax.id]]])
        cls.support_product = support
        cls.support = await get_model("ProductVariant").filter(product=support.id).first()
        Price = get_model("SubscriptionPrice")
        await Price.create(product=support.id, interval_unit="Month", price=50.0,
                           currency=cls.usd.id)
        await Price.create(product=support.id, interval_unit="Year", price=500.0,
                           currency=cls.usd.id)

    async def _add_support(self, sub, **vals):
        return (await get_model("SubscriptionLine").create(
            subscription=sub.id, product=self.support.id, description="Priority Support",
            charge_type="Recurring", quantity=1, **vals))[0]


class TestALineTakesItsProductsPriceForThePeriod(PeriodPriceBase):
    async def test_the_line_and_the_plan_line_take_the_periods_price(self):
        monthly = await self._subscribe(self.team, seats=1)
        yearly = await self._subscribe(self.team_yearly, seats=1, used=10, left=355)
        self.assertAlmostEqual((await self._add_support(monthly)).unit_price, 50.0)
        line = await self._add_support(yearly)
        self.assertAlmostEqual(line.unit_price, 500.0)          # not the 999 list price
        self.assertFalse(line.price_set)
        plan_line = (await get_model("PlanLine").create(
            plan=self.team_yearly.id, product=self.support.id, description="Support",
            charge_type="Recurring", quantity=1))[0]
        self.assertAlmostEqual(plan_line.unit_price, 500.0)

    async def test_a_price_given_is_a_price_set(self):
        sub = await self._subscribe(self.team, seats=1)
        line = await self._add_support(sub, unit_price=40.0)
        self.assertTrue(line.price_set)
        self.assertAlmostEqual(line.unit_price, 40.0)


class TestAChangeOfPeriodReprices(PeriodPriceBase):
    async def test_monthly_to_yearly_reprices_the_add_on_from_its_product(self):
        sub = await self._subscribe(self.team, seats=2)
        support = await self._add_support(sub)
        await sub.apply_changes()
        sub = await self._reload(sub)

        preview = await sub.preview_change(self.team_yearly.id)
        await sub.action_change_plan(self.team_yearly.id)

        sub = await self._reload(sub)
        line = next(l for l in sub.lines if l.id == support.id)
        self.assertAlmostEqual(line.unit_price, 500.0)
        self.assertFalse(line.price_set)
        # The year bills the plan's fee and seats and the support at its yearly price.
        self.assertAlmostEqual(preview["new_recurring_amount"], 500.0 + 2 * 100.0 + 500.0)
        rows = await get_model("SubscriptionBilledLine").filter(subscription=sub.id).all()
        self.assertAlmostEqual(sum(r.subtotal for r in rows), 1200.0)

    async def test_a_price_set_by_hand_stops_the_change_and_is_named(self):
        sub = await self._subscribe(self.team, seats=2)
        await get_model("SubscriptionLine").create(
            subscription=sub.id, description="Retainer", charge_type="Recurring", quantity=1,
            unit_price=50.0)
        with self.assertRaises(UserError) as refused:
            await sub.action_change_plan(self.team_yearly.id)
        self.assertIn("Retainer", str(refused.exception))
        with self.assertRaises(UserError):                       # refused when scheduled too
            await sub.action_change_plan(self.team_yearly.id, timing="At Period End")
        sub = await self._reload(sub)
        self.assertEqual(sub.recurring_plan_id, self.team.id)

    async def test_the_same_length_of_period_reprices_nothing(self):
        sub = await self._subscribe(self.team, seats=2)
        await self._add_support(sub, unit_price=45.0)            # set by hand: kept
        await sub.action_change_plan(self.business.id)
        sub = await self._reload(sub)
        line = next(l for l in sub.lines if l.product_id == self.support.id)
        self.assertAlmostEqual(line.unit_price, 45.0)


class TestAProductWithNoPriceForThePeriodIsRefused(PeriodPriceBase):
    async def test_change_line_to_a_product_priced_only_monthly_on_a_yearly_subscription(self):
        sub = await self._subscribe(self.team_yearly, seats=1, used=10, left=355)
        await get_model("SubscriptionPrice").filter(product=self.support_product.id,
                                                    interval_unit="Year").delete()
        line = self._line(sub, self.base)
        with self.assertRaises(UserError):
            await sub._line_change_price(line, self.support.id)


class TestPriceProductsPerPeriod(ChangePlanBase):
    async def test_plans_that_agree_price_the_product_and_lines_keep_theirs(self):
        sub = await self._subscribe(self.team, seats=2)
        await get_model("SubscriptionLine").filter(subscription=sub.id).update(price_set=False)
        Price = get_model("SubscriptionPrice")
        await Price.filter(product__in=[self.base.product_id, self.seat.product_id]).delete()
        # A second monthly plan pricing the base fee differently: the plans disagree on it.
        await self._plan("Other", "Month", base=55.0, seat=10.0)

        await price_products_per_period(None)
        await price_products_per_period(None)         # idempotent

        def prices(product_id, unit):
            return Price.filter(product=product_id, interval_unit=unit).all()
        # Monthly, the plans disagree (Team 10 a seat, Business 15; base fee 50, 80, 55): no
        # price is guessed. Yearly only Team Yearly sells them: its prices become the products'.
        self.assertEqual(await prices(self.seat.product_id, "Month"), [])
        self.assertEqual(await prices(self.base.product_id, "Month"), [])
        self.assertEqual([p.price for p in await prices(self.seat.product_id, "Year")], [100.0])
        self.assertEqual([p.price for p in await prices(self.base.product_id, "Year")], [500.0])
        self.assertTrue(all(l.price_set for l in (await self._reload(sub)).lines))


class TestAVariantsOwnPrice(PeriodPriceBase):
    async def test_a_price_added_on_the_variant_form_is_its_products_tier_price(self):
        # The variant form's Recurring Prices list sends only the variant.
        Price = get_model("SubscriptionPrice")
        price = (await Price.create(variant=self.support.id, interval_unit="Month",
                                    price=45.0, currency=self.usd.id))[0]
        self.assertEqual(price.product_id, self.support_product.id)
        self.assertAlmostEqual(
            await Price.price_for(self.support, 1, "Month", self.usd), 45.0)   # not the 50
