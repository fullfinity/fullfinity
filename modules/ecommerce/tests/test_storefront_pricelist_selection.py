# SPDX-License-Identifier: Apache-2.0
"""One pricelist answer per request, honoured by every surface that shows a price.

The storefront used to resolve a pricelist in exactly one place — cart creation — so a
customer on a negotiated list browsed the catalogue at list price and discovered their real
price only after adding to the basket. These tests pin the seam that fixed that
(``resolve_storefront_pricing``), the rules it resolves by, and the fact that the shopper's
own choice cannot be forged into one the merchant never offered.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce -k StorefrontPricelist
"""

from datetime import date

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.testing import TestCase

from fullfinity.modules.ecommerce.routes._pricing import (
    PRICELIST_COOKIE,
    offerable_pricelists,
    resolve_storefront_pricing,
)


class _FakeRequest:
    """The two things the resolver reads off a request: its cookies and (for the switch
    route) its state. A real Request needs an ASGI scope the resolver has no use for."""

    def __init__(self, cookies=None):
        self.cookies = dict(cookies or {})


async def _currency(code, symbol):
    Currency = get_model("Currency")
    existing = await Currency.filter(name=code).first()
    if existing:
        return existing
    return (await Currency.create(name=code, symbol=symbol, rounding=0.01))[0]


async def _pricelist(name, currency, discount_pct=None, company=None):
    Pricelist = get_model("Pricelist")
    vals = {"name": name, "currency": currency.id}
    if company is not None:
        vals["company"] = company.id
    pricelist = (await Pricelist.create(**vals))[0]
    if discount_pct:
        await get_model("PricelistItem").create(
            pricelist=pricelist.id,
            applied_on="All Products",
            rule_type="Discount",
            discount_pct=discount_pct,
        )
    return pricelist


class TestStorefrontPricelistSelection(TestCase):
    async def setUp(self):
        Website = get_model("Website")
        Product = get_model("Product")
        Contact = get_model("Contact")

        self.usd = await _currency("USD", "$")
        self.eur = await _currency("EUR", "€")

        self.list_usd = await _pricelist("Retail USD", self.usd)
        self.list_eur = await _pricelist("Retail EUR", self.eur)
        # A negotiated list: 20% off, never offered in the picker.
        self.trade = await _pricelist("Trade", self.usd, discount_pct=20.0)

        self.website = (
            await Website.create(
                name="Pricelist Test Store",
                shop_pricelist=self.list_usd.id,
                shop_selectable_pricelists=[["link", [self.list_usd.id, self.list_eur.id]]],
            )
        )[0]

        self.product = (await Product.create(name="Pricelist Probe Widget", sale_price=100.0))[0]
        self.variant = await get_model("ProductVariant").filter(product=self.product.id).first()

        self.trade_contact = (
            await Contact.create(name="Trade Buyer", pricelist=self.trade.id)
        )[0]

    # --- what resolves, and in which order -------------------------------------------

    async def test_anonymous_visitor_gets_the_storefront_default(self):
        pricing = await resolve_storefront_pricing(_FakeRequest(), self.website)

        self.assertEqual(pricing.pricelist.id, self.list_usd.id)
        self.assertEqual(pricing.currency.name, "USD")

    async def test_negotiated_pricelist_beats_the_storefront_default(self):
        pricing = await resolve_storefront_pricing(
            _FakeRequest(), self.website, contact=self.trade_contact
        )

        self.assertEqual(pricing.pricelist.id, self.trade.id)

    async def test_negotiated_pricelist_is_offered_alongside_the_public_ones(self):
        """A starting point, not a cage — the B2B buyer can still check the EUR list."""
        pricing = await resolve_storefront_pricing(
            _FakeRequest(), self.website, contact=self.trade_contact
        )

        offered = [p.id for p in pricing.options]
        self.assertIn(self.trade.id, offered)
        self.assertIn(self.list_eur.id, offered)

    async def test_shopper_choice_wins_over_both(self):
        request = _FakeRequest({PRICELIST_COOKIE: str(self.list_eur.id)})

        pricing = await resolve_storefront_pricing(
            request, self.website, contact=self.trade_contact
        )

        self.assertEqual(pricing.pricelist.id, self.list_eur.id)
        self.assertEqual(pricing.currency.name, "EUR")

    async def test_a_cookie_naming_an_unoffered_pricelist_is_refused(self):
        """The cookie is visitor-writable, so it names a choice — it does not grant one.

        Trusting it would let anyone hand-write their way onto a merchant's negotiated
        trade list, which is the whole reason the value is validated rather than read.
        """
        Contact = get_model("Contact")
        stranger = (await Contact.create(name="Curious Stranger"))[0]
        request = _FakeRequest({PRICELIST_COOKIE: str(self.trade.id)})

        pricing = await resolve_storefront_pricing(request, self.website, contact=stranger)

        self.assertEqual(pricing.pricelist.id, self.list_usd.id)

    async def test_a_nonsense_cookie_falls_back_rather_than_raising(self):
        for value in ("", "abc", "-1", "999999999"):
            pricing = await resolve_storefront_pricing(
                _FakeRequest({PRICELIST_COOKIE: value}), self.website
            )
            self.assertEqual(pricing.pricelist.id, self.list_usd.id, value)

    async def test_no_selectable_pricelists_means_no_selector(self):
        Website = get_model("Website")
        plain = (await Website.create(name="Single Currency Store", shop_pricelist=self.list_usd.id))[0]

        pricing = await resolve_storefront_pricing(_FakeRequest(), plain)

        self.assertFalse(pricing.selectable)
        self.assertEqual(len(pricing.options), 1)

    # --- country groups, which nothing used to consult ---------------------------------

    async def test_country_restricted_pricelist_is_withheld_when_country_is_unknown(self):
        """`Pricelist.country_groups` was declared, shown on the backend form, and read by
        no resolver anywhere. It now filters what the storefront will offer."""
        CountryGroup = get_model("CountryGroup")
        Country = get_model("Country")
        Website = get_model("Website")

        country = await Country.filter().first()
        group = (await CountryGroup.create(name="Pricelist Test Region"))[0]
        await group.update(countries=[["link", [country.id]]])

        regional = await _pricelist("Regional", self.usd)
        await regional.update(country_groups=[["link", [group.id]]])

        site = (
            await Website.create(
                name="Regional Store",
                shop_pricelist=self.list_usd.id,
                shop_selectable_pricelists=[["link", [self.list_usd.id, regional.id]]],
            )
        )[0]

        # Anonymous: no country to judge by, so a market-restricted list is not offered.
        offered = await offerable_pricelists(site)
        self.assertNotIn(regional.id, [p.id for p in offered])

        # A customer in that market gets it.
        buyer = (await get_model("Contact").create(name="Regional Buyer", country=country.id))[0]
        offered = await offerable_pricelists(site, contact=buyer)
        self.assertIn(regional.id, [p.id for p in offered])

    # --- the price a shopper is SHOWN is the price they are charged ---------------------

    async def test_resolved_pricing_prices_the_variant_through_the_pricelist(self):
        """The catalogue bug in one assertion: a 20% list must not quote 100."""
        pricing = await resolve_storefront_pricing(
            _FakeRequest(), self.website, contact=self.trade_contact
        )

        self.assertEqual(await pricing.price(self.variant), 80.0)

    async def test_catalogue_card_and_cart_line_agree(self):
        """What the grid shows and what the cart charges come from the same resolution.

        Before this, the grid read `sale_price` and only the cart consulted the pricelist,
        so a trade customer browsed at 100 and was charged 80 — or, on a marked-up list,
        the other way round.
        """
        SaleOrder = get_model("SaleOrder")

        pricing = await resolve_storefront_pricing(
            _FakeRequest(), self.website, contact=self.trade_contact
        )
        card_price = await pricing.price(self.variant)

        cart = await SaleOrder.get_or_create_cart(
            session_id="pricelist-agreement-session",
            contact=self.trade_contact,
            website=self.website,
        )
        await cart.fetch_related("pricelist")
        cart_price = await cart.pricelist.get_product_price(self.variant, 1)

        self.assertEqual(card_price, cart_price)

    async def test_shop_currency_wins_when_no_pricelist_was_ever_chosen(self):
        """`shop_currency` must not become a setting that silently does nothing.

        A storefront with no pricelist configured still resolves one — the global list the
        install shipped with. Letting *that* currency win would override the merchant's
        explicit `shop_currency` on precisely the sites that set it, which is the orphan
        -setting failure: a field on the form that changes nothing on the page.
        """
        Website = get_model("Website")
        jpy = await _currency("JPY", "¥")
        site = (await Website.create(name="Yen Store", shop_currency=jpy.id))[0]

        pricing = await resolve_storefront_pricing(_FakeRequest(), site)

        self.assertEqual(pricing.currency.name, "JPY")

    async def test_a_configured_shop_pricelist_beats_shop_currency(self):
        """The other half: once the merchant names a pricelist, its currency is the answer —
        a pricelist carries the currency its rules are written in, and showing those figures
        under a different symbol is the mislabelling this whole seam exists to stop."""
        Website = get_model("Website")
        jpy = await _currency("JPY", "¥")
        site = (
            await Website.create(
                name="Yen Store With Pricelist",
                shop_currency=jpy.id,
                shop_pricelist=self.list_eur.id,
            )
        )[0]

        pricing = await resolve_storefront_pricing(_FakeRequest(), site)

        self.assertEqual(pricing.currency.name, "EUR")

    async def test_currency_follows_the_chosen_pricelist(self):
        """There is no separate currency switch — choosing a list chooses its currency."""
        eur = await resolve_storefront_pricing(
            _FakeRequest({PRICELIST_COOKIE: str(self.list_eur.id)}), self.website
        )
        usd = await resolve_storefront_pricing(
            _FakeRequest({PRICELIST_COOKIE: str(self.list_usd.id)}), self.website
        )

        self.assertEqual(eur.currency.name, "EUR")
        self.assertEqual(usd.currency.name, "USD")


class TestStorefrontPricelistSwitchCart(TestCase):
    """Switching pricelist carries the open basket across."""

    async def setUp(self):
        Website = get_model("Website")
        Product = get_model("Product")

        self.usd = await _currency("USD", "$")
        self.eur = await _currency("EUR", "€")
        self.list_usd = await _pricelist("Switch Retail USD", self.usd)
        self.list_eur = await _pricelist("Switch Retail EUR", self.eur, discount_pct=10.0)

        # Pin the rate rather than inheriting whatever the seed carries: this test asserts a
        # converted figure, so the rate is part of its arithmetic and must be visible in it.
        # 1 EUR = 1.25 USD, and the company books in USD.
        #
        # Upserted, not inserted: (currency, company, date) is unique, and today's row for this
        # pair is contended — the seed may carry one and other suites pin their own. Inserting
        # blind made whichever fixture ran second die on the constraint, in a suite that has
        # nothing to do with this one.
        CurrencyRate = get_model("CurrencyRate")
        company = await get_user_company(None)
        today = date.today()
        existing = await CurrencyRate.filter(
            currency=self.eur.id, company=company.id, date=today
        ).first()
        if existing:
            await existing.update(rate=1.25)
        else:
            await CurrencyRate.create(
                currency=self.eur.id, company=company.id, rate=1.25, date=today
            )

        self.website = (
            await Website.create(
                name="Switch Test Store",
                shop_pricelist=self.list_usd.id,
                shop_selectable_pricelists=[["link", [self.list_usd.id, self.list_eur.id]]],
            )
        )[0]
        self.product = (await Product.create(name="Switch Probe Widget", sale_price=50.0))[0]
        self.variant = await get_model("ProductVariant").filter(product=self.product.id).first()

    async def test_find_open_cart_never_creates_one(self):
        """The switch route re-prices an EXISTING basket. If the lookup created one, every
        click of the currency control would leave an empty order behind."""
        SaleOrder = get_model("SaleOrder")

        found = await SaleOrder.find_open_cart("no-such-session", None)

        self.assertIsNone(found)

    async def test_switching_repricies_the_open_cart_and_moves_its_currency(self):
        from fullfinity.modules.ecommerce.routes._pricing import repriced_cart_lines

        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        cart = await SaleOrder.get_or_create_cart(
            session_id="switch-session", contact=None, website=self.website
        )
        await SaleOrderLine.create(
            order=cart.id,
            product_variant=self.variant.id,
            description="Switch Probe Widget",
            quantity=2,
            unit_price=50.0,
        )

        pricing = await resolve_storefront_pricing(
            _FakeRequest({PRICELIST_COOKIE: str(self.list_eur.id)}), self.website
        )
        await repriced_cart_lines(cart, pricing)

        await cart.fetch_related("lines", "currency", "pricelist")
        self.assertEqual(cart.pricelist.id, self.list_eur.id)
        self.assertEqual(cart.currency.name, "EUR")
        # The product's 50 is a USD list price; the euro list quotes in euros. So it converts
        # FIRST (50 USD / 1.25 = 40 EUR) and the rule's 10% comes off the euro figure — the
        # customer is being offered "10% off" and must see 10% off a price in their currency.
        # This asserted 45.0, which is the dollar price discounted and relabelled: the same
        # number wearing a euro sign, for an amount nobody ever quoted.
        self.assertEqual(cart.lines[0].unit_price, 36.0)
