# SPDX-License-Identifier: Apache-2.0
"""The Sales Overview's money is one currency, and its figures are the reader's.

It used to add up `saleorder.total` in raw SQL: every order's total in ITS OWN currency,
summed as plain numbers and shown with the company's symbol — and, raw SQL being raw, a
salesperson limited to their own orders saw the whole company's pipeline.

Run: ./fullfinity-server -c config.yaml test --module sales -k test_overview_figures
"""

from datetime import date

from fullfinity.engine.base import as_company, elevate, get_model, get_user_company
from fullfinity.engine.context import env_ctx
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.testing import TestCase


class OverviewFiguresTest(TestCase):
    async def setUp(self):
        self.company = await get_user_company(None)
        await self.company.fetch_related("currency")
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")
        with elevate():
            self.foreign = await Currency.filter(name__neq=self.company.currency.name).include_archived().first()
            if not self.foreign.active:
                await self.foreign.update(active=True)
            existing = await CurrencyRate.filter(
                currency=self.foreign.id, company=self.company.id, date=date.today()
            ).first()
            if existing:
                await existing.update(rate=0.5)
            else:
                await CurrencyRate.create(
                    currency=self.foreign.id, company=self.company.id, rate=0.5, date=date.today()
                )
        self.customer = (await get_model("Contact").create(name="Overview FX Customer", is_customer=True))[0]
        product = (await get_model("Product").create(name="Overview FX Item", sale_allowed=True, track_inventory=False))[0]
        self.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def _quote(self, currency, user=None):
        # An order takes its currency from its pricelist.
        pricelist = (await get_model("Pricelist").create(name=f"Overview {currency.name}", currency=currency.id))[0]
        order = (await get_model("SaleOrder").create(
            contact=self.customer.id, pricelist=pricelist.id, currency=currency.id,
            **({"user": user.id} if user else {}),
        ))[0]
        await get_model("SaleOrderLine").create(
            order=order.id, product_variant=self.variant.id, quantity=1, unit_price=1000.0,
            display_type="Product", description="Overview FX Line",
        )
        return await get_model("SaleOrder").filter(id=order.id).first()

    async def _quotation_value(self):
        env = env_ctx.get()
        with as_company(self.company.id):  # a request always acts for a company
            metrics = await get_model("SalesOverview")._compute(env, company_ids=env.active_company_ids)
        return metrics["quotation_value"]

    async def test_foreign_orders_are_converted_before_they_are_added(self):
        before = await self._quotation_value()
        home = await self._quote(self.company.currency)
        foreign = await self._quote(self.foreign)
        self.assertEqual(foreign.currency_id, self.foreign.id)
        expected = home.total + await amount_in(foreign.total, self.foreign.id, self.company.currency.id, self.company.id)
        self.assertGreater(abs(foreign.total - (expected - home.total)), 1)  # a real conversion
        self.assertAlmostEqual(await self._quotation_value() - before, expected, places=2)

    async def test_average_lowest_and_highest_compare_like_for_like(self):
        home = await self._quote(self.company.currency)
        foreign = await self._quote(self.foreign)
        converted = await amount_in(foreign.total, self.foreign.id, self.company.currency.id, self.company.id)
        both = get_model("SaleOrder").filter(id__in=[home.id, foreign.id])
        with as_company(self.company.id):
            low = await both.min("total", in_currency=self.company.currency)
            high = await both.max("total", in_currency=self.company.currency)
            mean = await both.avg("total", in_currency=self.company.currency)
        self.assertAlmostEqual(low, min(home.total, converted), places=2)
        self.assertAlmostEqual(high, max(home.total, converted), places=2)
        self.assertAlmostEqual(mean, (home.total + converted) / 2, places=2)

    async def test_a_salesperson_sees_their_own_pipeline(self):
        rep = await self.role_user("sales_user_group")
        mine = await self._quote(self.company.currency, user=rep)
        await self._quote(self.company.currency)  # someone else's
        async with self.act_as_role("sales_user_group"):
            value = await self._quotation_value()
        with elevate():
            own = await get_model("SaleOrder").filter(
                user=rep.id, state__in=["Quote", "Sent"]
            ).sum("total", in_currency=self.company.currency)
        self.assertAlmostEqual(value, own, places=2)
        self.assertGreaterEqual(value, mine.total)
