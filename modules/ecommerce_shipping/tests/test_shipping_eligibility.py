# SPDX-License-Identifier: Apache-2.0
"""Checkout offers only the methods that can actually deliver THIS order.

Every restriction here is one the merchant already declares on the shipping method, and
checkout offered straight past all of them: `ecom_shipping_options` returned every active
method to every buyer, so a courier limited to two countries was presented to a shopper in a
third, and another company's method was offered as if it were this one's.

Rule COVERAGE is a judgement call rather than a plain bug, and these tests pin the judgement
that is implemented: a method whose bands do not reach this order cannot price it, so it is
not an option for it. `_get_price_from_rules` returns 0 when nothing matches, which is
indistinguishable from "genuinely free", so offering it anyway quotes free carriage.

The cost of that choice is real and NOT covered here: a shop whose only method is rule-based
can end up showing a shopper no options at all. That case wants its own message on the
checkout page, and until it has one this trades a silent undercharge for a silent dead end.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce_shipping -k Eligibility
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestShippingEligibility(TestCase):
    async def setUp(self):
        self.ShippingMethod = get_model("ShippingMethod")
        SaleOrder = get_model("SaleOrder")
        Product = get_model("Product")

        # Built through `get_or_create_cart` — the storefront's own entry point — so the order
        # carries what a real cart carries instead of a hand-assembled subset.
        Website = get_model("Website")
        website = await Website.filter().first()
        if website is None:
            website = (await Website.create(name="Eligibility Site"))[0]
        customer = (await get_model("Contact").create(name="Eligibility Buyer"))[0]
        self.order = await SaleOrder.get_or_create_cart(contact=customer, website=website)

        # One line worth 100, so the rule inputs are non-zero and knowable.
        product = (await Product.create(name="Eligibility Widget", sale_price=100.0))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        await get_model("SaleOrderLine").create(
            order=self.order,
            product_variant=variant.id,
            quantity=1,
            unit_price=100.0,
            description="Eligibility Widget",
        )
        self.order = await SaleOrder.filter(id=self.order.id).prefetch_related("lines").first()

        # `product` is required on a method: the service product its order line is written
        # against. One shared carriage product serves every method below.
        self.carriage = (await Product.create(name="Eligibility Carriage"))[0]

    async def _method(self, name, **vals):
        vals.setdefault("product", self.carriage.id)
        return (await self.ShippingMethod.create(name=name, **vals))[0]

    async def _rule(self, method, low, high, price=5.0):
        await get_model("ShippingPriceRule").create(
            shipping_method=method.id,
            min_value=low,
            max_value=high,
            price_type="Fixed Amount",
            price=price,
        )

    async def _offered(self):
        return {m.name for m in await self.order.ecom_shipping_options()}

    # --- baseline ----------------------------------------------------------------------

    async def test_an_unrestricted_method_is_offered(self):
        """Nothing declared means available, and stays that way."""
        await self._method("Elig Plain", delivery_type="Fixed Price", fixed_price=5.0)
        self.assertIn("Elig Plain", await self._offered())

    async def test_a_fixed_price_method_needs_no_rules(self):
        """Only the rule-priced types are judged on coverage — a flat fee always prices."""
        await self._method("Elig Flat", delivery_type="Fixed Price", fixed_price=3.0)
        self.assertIn("Elig Flat", await self._offered())

    # --- rule coverage -----------------------------------------------------------------

    async def test_a_rule_based_method_with_no_covering_rule_is_withheld(self):
        """Banded 0–10, asked to carry an order of 100. It cannot price this order, and
        offering it anyway quotes zero — carriage the shop absorbs without noticing."""
        method = await self._method("Elig Banded", delivery_type="Based on Order Total")
        await self._rule(method, 0.0, 10.0)

        self.assertNotIn(
            "Elig Banded",
            await self._offered(),
            "a method whose bands do not reach this order's value was offered; it prices such "
            "an order at 0, so the shop would have carried it free",
        )

    async def test_the_same_method_is_offered_once_a_rule_covers_the_order(self):
        """The guard is about COVERAGE, not about hiding rule-based methods."""
        method = await self._method("Elig Wide", delivery_type="Based on Order Total")
        await self._rule(method, 0.0, 1000.0, price=7.0)

        self.assertIn("Elig Wide", await self._offered())

    async def test_an_open_ended_band_covers_everything_above_its_floor(self):
        """`max_value` empty means unlimited — a top band is not a ceiling."""
        method = await self._method("Elig Open", delivery_type="Based on Order Total")
        await self._rule(method, 50.0, None, price=9.0)

        self.assertIn("Elig Open", await self._offered())

    async def test_a_zero_maximum_is_a_ceiling_not_unlimited(self):
        """Blank and 0 are different answers: `max_value or inf` read 0 as unlimited and
        offered (and priced) a band of 0–0 on an order of 100."""
        method = await self._method("Elig Zero Cap", delivery_type="Based on Order Total")
        await self._rule(method, 0.0, 0.0, price=9.0)

        self.assertNotIn("Elig Zero Cap", await self._offered())
        self.assertEqual(await method.compute_shipping_price(subtotal=100.0, total=100.0), 0.0)

    async def test_a_rule_based_method_with_no_rules_at_all_is_withheld(self):
        """`compute_shipping_price` returns 0.0 for a rule-based method with no rules — the
        same free-carriage hole reached by a different route."""
        await self._method("Elig Ruleless", delivery_type="Based on Weight")
        self.assertNotIn("Elig Ruleless", await self._offered())

    # --- company -----------------------------------------------------------------------

    async def test_another_companys_method_is_not_offered(self):
        """A method belonging to one legal entity is not another's to sell."""
        Currency = get_model("Currency")
        usd = await Currency.filter(name="USD").first()
        stranger = (
            await get_model("Company").create(
                name="Elig Other Co",
                identifier="elig_other_co",
                **({"currency": usd.id} if usd else {}),
            )
        )[0]
        await self._method(
            "Elig Foreign", delivery_type="Fixed Price", fixed_price=5.0, company=stranger.id
        )

        if self.order.company_id is None:
            self.skipTest("order carries no company, so there is nothing to differ from")
        self.assertNotIn("Elig Foreign", await self._offered())

    # --- applying: only an OFFERED method can be applied --------------------------------
    #
    # The method id reaches `ecom_apply_shipping` from a public request (the cart's shipping
    # route and checkout). Offering only eligible methods closes nothing if applying takes
    # any active id: an uncovered rule-based method, named directly, priced the order at 0.

    async def _shipping_lines(self):
        order = await get_model("SaleOrder").filter(id=self.order.id).prefetch_related("lines").first()
        return [line for line in (order.lines or []) if line.is_shipping_line]

    async def test_an_uncovered_rule_based_method_cannot_be_applied_by_id(self):
        method = await self._method("Elig Banded Apply", delivery_type="Based on Order Total")
        await self._rule(method, 0.0, 10.0)

        self.assertIsNone(await self.order.ecom_apply_shipping(method.id))
        self.assertEqual(
            await self._shipping_lines(), [], "a method that cannot price this order was applied"
        )

    async def test_a_method_restricted_to_another_country_cannot_be_applied(self):
        Country = get_model("Country")
        countries = await Country.filter().order_by("id ASC").limit(2).all()
        if len(countries) < 2:
            self.skipTest("needs two countries")
        home, abroad = countries
        address = (
            await get_model("Contact").create(name="Elig Address", country=home.id)
        )[0]
        await self.order.update(delivery_address=address.id)
        method = await self._method(
            "Elig Abroad Only", delivery_type="Fixed Price", fixed_price=4.0,
            countries=[["link", [abroad.id]]],
        )

        self.assertIsNone(await self.order.ecom_apply_shipping(method.id))
        self.assertEqual(await self._shipping_lines(), [])

    async def test_an_offered_method_is_applied(self):
        method = await self._method("Elig Offered", delivery_type="Fixed Price", fixed_price=6.0)
        price = await self.order.ecom_apply_shipping(method.id)
        self.assertAlmostEqual(float(price), 6.0, places=2)
        self.assertEqual(len(await self._shipping_lines()), 1)
