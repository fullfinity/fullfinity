# SPDX-License-Identifier: Apache-2.0
"""A shipping method's amounts are in its company's currency; an order is in its own.

The fixed price, the free-over threshold and an order-total method's bands are written once,
in the method's currency, and an order in another currency used to read them as its own: a
$10 fee was charged as €10, and free shipping over $100 began at €100. They now cross over at
the order's date (`ShippingMethod.compute_shipping_price`).

Run with:
    ./fullfinity-server -c config.yaml test --module sale_shipping -k test_shipping_currency
"""

from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class ShippingCurrencyTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.company = await get_user_company(None)
        await self.company.fetch_related("currency")
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")
        with elevate():
            self.foreign = await (
                Currency.filter(name__neq=self.company.currency.name).include_archived().first()
            )
            if not self.foreign.active:
                await self.foreign.update(active=True)
            # 1 foreign unit = 0.5 home units, so a home amount doubles in the foreign one.
            existing = await CurrencyRate.filter(
                currency=self.foreign.id, company=self.company.id, date=date.today()
            ).first()
            if existing:
                await existing.update(rate=0.5)
            else:
                await CurrencyRate.create(
                    currency=self.foreign.id, company=self.company.id, rate=0.5, date=date.today()
                )
        self.carriage = (await get_model("Product").create(
            name="Currency Carriage", track_inventory=False, sale_allowed=True,
        ))[0]

    async def _order(self, amount):
        pricelist = (await get_model("Pricelist").create(
            name="Foreign List", currency=self.foreign.id,
        ))[0]
        contact = (await get_model("Contact").create(name="Foreign Buyer"))[0]
        order = (await get_model("SaleOrder").create(
            contact=contact.id, pricelist=pricelist.id, currency=self.foreign.id,
        ))[0]
        product = (await get_model("Product").create(name="Foreign Widget", track_inventory=False))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", product_variant=variant.id,
            quantity=1, unit_price=amount, description="Foreign Widget",
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.currency_id, self.foreign.id, "the order must really be in the foreign currency")
        return order

    async def _method(self, **vals):
        vals.setdefault("delivery_type", "Fixed Price")
        return (await get_model("ShippingMethod").create(
            name="Currency Courier", product=self.carriage.id, company=self.company.id, **vals,
        ))[0]

    async def test_a_fixed_price_is_charged_in_the_orders_currency(self):
        method = await self._method(fixed_price=10.0)
        order = await self._order(40.0)

        price = await order.apply_shipping_method(method)

        self.assertAlmostEqual(price, 20.0, places=2, msg="10 home units is 20 foreign — 10 is the bug")
        await order.fetch_related("lines")
        shipping = [line.unit_price for line in order.lines if line.is_shipping_line]
        self.assertEqual(shipping, [20.0])

    async def test_free_over_compares_the_orders_total_in_the_methods_currency(self):
        method = await self._method(fixed_price=10.0, free_over=100.0)

        # 150 foreign is 75 home: below the 100 home threshold, so carriage is charged.
        below = await self._order(150.0)
        self.assertGreater(below.total, 100.0)
        self.assertAlmostEqual(await below.shipping_price_for(method), 20.0, places=2)
        self.assertFalse(await below.shipping_is_free(method))

        # 250 foreign is 125 home: over it.
        over = await self._order(250.0)
        self.assertAlmostEqual(await over.shipping_price_for(method), 0.0, places=2)
        self.assertTrue(await over.shipping_is_free(method))

    async def test_an_order_total_band_is_matched_and_priced_in_the_methods_currency(self):
        method = await self._method(delivery_type="Based on Order Total")
        Rule = get_model("ShippingPriceRule")
        await Rule.create(shipping_method=method.id, min_value=0.0, max_value=100.0,
                          price_type="Fixed Amount", price=8.0)
        await Rule.create(shipping_method=method.id, min_value=100.0, max_value=None,
                          price_type="Percentage", price=10.0)

        # 120 foreign is 60 home — the first band, 8 home = 16 foreign. Read as 120, the
        # order landed in the second band.
        order = await self._order(120.0)
        self.assertAlmostEqual(await order.shipping_price_for(method), 16.0, places=2)

        # 300 foreign is 150 home — 10% of it is 15 home = 30 foreign, 10% of the order.
        order = await self._order(300.0)
        self.assertAlmostEqual(await order.shipping_price_for(method), 30.0, places=2)

    async def test_a_band_a_foreign_order_falls_outside_makes_the_method_unavailable(self):
        method = await self._method(delivery_type="Based on Order Total")
        await get_model("ShippingPriceRule").create(
            shipping_method=method.id, min_value=0.0, max_value=100.0,
            price_type="Fixed Amount", price=8.0,
        )
        inputs = await (await self._order(150.0))._shipping_pricing_inputs()
        self.assertTrue(await method.can_price(**inputs), "150 foreign is 75 home, inside 0–100")

        inputs = await (await self._order(250.0))._shipping_pricing_inputs()
        self.assertFalse(await method.can_price(**inputs), "250 foreign is 125 home, past the band")
