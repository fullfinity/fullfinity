# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class ShippingTestBase(TestCase):
    """Shared setup: a company and a shipping-service product."""

    async def setUp(self):
        Company = get_model("Company")
        Product = get_model("Product")

        self.company = await Company.create(name="Shipping Co")
        self.product = await Product.create(
            name="Delivery Service",
            sale_allowed=True,
            purchase_allowed=False,
            track_inventory=False,
        )

    async def _method(self, **vals):
        ShippingMethod = get_model("ShippingMethod")
        vals.setdefault("product", self.product.id)
        vals.setdefault("company", self.company.id)
        return await ShippingMethod.create(name=vals.pop("name", "Method"), **vals)

    async def _price(self, method, **inputs):
        """Price `method` for an order of this company, in the company's own currency."""
        await self.company.fetch_related("currency")
        return await method.compute_shipping_price(
            currency=self.company.currency, company_id=self.company.id, **inputs
        )


class TestShippingPricing(ShippingTestBase):
    """Tests for the pure `compute_shipping_price` calculation."""

    async def test_fixed_price_shipping(self):
        """Fixed Price shipping returns the configured fixed_price."""
        method = await self._method(
            name="Flat Rate",
            delivery_type="Fixed Price",
            fixed_price=9.99,
        )
        price = await self._price(method, subtotal=100.0, total=100.0)
        self.assertAlmostEqual(price, 9.99, places=2)

    async def test_free_shipping_type(self):
        """Free Shipping always returns zero."""
        method = await self._method(name="Free", delivery_type="Free Shipping")
        price = await self._price(method, subtotal=5.0, total=5.0)
        self.assertAlmostEqual(price, 0.0, places=2)

    async def test_free_over_threshold(self):
        """Fixed Price becomes free when total >= free_over."""
        method = await self._method(
            name="Free Over 50",
            delivery_type="Fixed Price",
            fixed_price=10.0,
            free_over=50.0,
        )
        self.assertAlmostEqual(await self._price(method, total=100.0), 0.0, places=2)
        self.assertAlmostEqual(await self._price(method, total=40.0), 10.0, places=2)

    async def test_based_on_order_total_uses_rules(self):
        """Based on Order Total selects the matching price rule."""
        ShippingPriceRule = get_model("ShippingPriceRule")
        method = await self._method(name="Total Based", delivery_type="Based on Order Total")
        await ShippingPriceRule.create(
            shipping_method=method.id, min_value=0.0, max_value=99.99,
            price_type="Fixed Amount", price=15.0,
        )
        await ShippingPriceRule.create(
            shipping_method=method.id, min_value=100.0, max_value=500.0,
            price_type="Fixed Amount", price=8.0,
        )
        # subtotal=200 => second rule => $8
        price = await self._price(method, subtotal=200.0, total=200.0)
        self.assertAlmostEqual(price, 8.0, places=2)

    async def test_based_on_weight_uses_rules(self):
        """Based on Weight selects the matching rule by summed weight."""
        ShippingPriceRule = get_model("ShippingPriceRule")
        method = await self._method(name="Weight Based", delivery_type="Based on Weight")
        await ShippingPriceRule.create(
            shipping_method=method.id, min_value=0.0, max_value=5.0,
            price_type="Fixed Amount", price=7.5,
        )
        await ShippingPriceRule.create(
            shipping_method=method.id, min_value=5.0, max_value=20.0,
            price_type="Fixed Amount", price=15.0,
        )
        price = await self._price(method, weight=8.0)
        self.assertAlmostEqual(price, 15.0, places=2)


class TestShippingRestrictions(ShippingTestBase):
    """Country restriction on a shipping method."""

    async def test_country_restriction(self):
        """A shipping method can be restricted to specific countries via M2M."""
        Country = get_model("Country")
        FkShippingMethodCountry = get_model("FkShippingMethodCountry")
        ShippingMethod = get_model("ShippingMethod")

        method = await self._method(
            name="Domestic Only", delivery_type="Fixed Price", fixed_price=5.0,
        )
        country = await Country.filter(code="US").first()
        if not country:
            country = await Country.create(name="United States", code="US")

        await FkShippingMethodCountry.create(shipping_method=method.id, country=country.id)

        method = await ShippingMethod.filter(id=method.id).first()
        await method.fetch_related("countries")
        self.assertIsNotNone(method.countries)
        self.assertIn(country.id, [c.id for c in method.countries])


class TestShippingRuleBands(ShippingTestBase):
    """A rule band with no Maximum has no upper limit; a Maximum of 0 is a real 0.

    Pricing and checkout eligibility are one answer (`ShippingMethod._rule_for`): pricing
    used to charge the last band's price past the last band while checkout hid the method,
    and a Maximum of 0 was read as unlimited.
    """

    async def _banded(self, last_max):
        ShippingPriceRule = get_model("ShippingPriceRule")
        method = await self._method(name="Banded", delivery_type="Based on Weight")
        await ShippingPriceRule.create(
            shipping_method=method.id, min_value=0.0, max_value=5.0, price_type="Fixed Amount", price=7.5,
        )
        vals = dict(shipping_method=method.id, min_value=5.0, price_type="Fixed Amount", price=15.0)
        if last_max is not None:
            vals["max_value"] = last_max
        await ShippingPriceRule.create(**vals)
        return method

    async def test_past_the_last_band_is_not_priced(self):
        method = await self._banded(20.0)
        # Charged the last band's 15.0 before the fix, though checkout hid the method.
        self.assertAlmostEqual(await self._price(method, weight=30.0), 0.0, places=2)
        await method.fetch_related("price_rules")
        self.assertIsNone(method._rule_for(method.price_rules, 30.0))

    async def test_a_blank_maximum_has_no_upper_limit(self):
        method = await self._banded(None)
        self.assertAlmostEqual(await self._price(method, weight=300.0), 15.0, places=2)

    async def test_a_zero_maximum_is_a_real_ceiling(self):
        ShippingPriceRule = get_model("ShippingPriceRule")
        method = await self._method(name="Zero Ceiling", delivery_type="Based on Quantity")
        await ShippingPriceRule.create(
            shipping_method=method.id, min_value=0.0, max_value=0.0, price_type="Fixed Amount", price=3.0,
        )
        await method.fetch_related("price_rules")
        # `max_value or inf` read this rule as covering every quantity.
        self.assertIsNone(method._rule_for(method.price_rules, 4.0))

    async def test_legacy_zero_ceilings_are_migrated_to_blank(self):
        """Fixture for the `clear_zero_rule_ceilings` data ledger entry."""
        from fullfinity.modules.shipping.migrations import clear_zero_rule_ceilings

        ShippingPriceRule = get_model("ShippingPriceRule")
        method = await self._method(name="Legacy", delivery_type="Based on Weight")
        legacy = await ShippingPriceRule.create(
            shipping_method=method.id, min_value=10.0, max_value=0.0, price_type="Fixed Amount", price=9.0,
        )
        banded = await ShippingPriceRule.create(
            shipping_method=method.id, min_value=0.0, max_value=10.0, price_type="Fixed Amount", price=4.0,
        )
        await clear_zero_rule_ceilings(self.env)
        conn = self.env.conn
        self.assertIsNone(await conn.fetchval('SELECT max_value FROM "shippingpricerule" WHERE id=$1', legacy.id))
        self.assertEqual(await conn.fetchval('SELECT max_value FROM "shippingpricerule" WHERE id=$1', banded.id), 10.0)


class TestShippingMethodCurrency(ShippingTestBase):
    """A method's prices name a currency: its company's, or — a method shared by the group —
    the currency of the company reading it. They used to be bare numbers."""

    async def _currency_of(self, method_id):
        method = await get_model("ShippingMethod").filter(id=method_id).first()
        await method.fetch_related("currency")
        return method.currency.id

    async def test_prices_name_the_company_currency(self):
        from fullfinity.engine.base import as_company

        Currency = get_model("Currency")
        usd = await Currency.filter(name="USD").include_archived().first()
        eur = await Currency.filter(name="EUR").include_archived().first()
        euro_co = await get_model("Company").create(name="Euro Shipping Co", currency=eur.id)
        dollar_co = await get_model("Company").create(name="Dollar Shipping Co", currency=usd.id)

        restricted = await self._method(name="Euro Courier", company=euro_co.id, fixed_price=7.5)
        shared = await self._method(name="Group Courier", company=None, fixed_price=5.0)

        with as_company(euro_co.id):
            self.assertEqual(await self._currency_of(restricted.id), eur.id)
            self.assertEqual(await self._currency_of(shared.id), eur.id)
        with as_company(dollar_co.id):
            self.assertEqual(
                await self._currency_of(shared.id), usd.id,
                "a shared method reads in the currency of the company reading it",
            )
