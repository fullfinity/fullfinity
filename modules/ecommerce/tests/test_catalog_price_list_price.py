# SPDX-License-Identifier: Apache-2.0
"""A discounted price is only expressible as a PAIR — and the storefront now carries both.

Every price a shopper sees is resolved through their pricelist, and the figure it was
derived FROM was thrown away at the point of resolution. So a customer on a negotiated
20%-off list saw the reduced number with nothing beside it: the discount they had been
granted was invisible on the grid, the product page, and every merchandising strip. The CSS
for a strikethrough had been written and was reachable from no markup, because no route
produced a second number to put in it.

These tests pin the pair end to end: that it is computed, that the INDEX carries it (a
cached row must be able to render the same card as a live one), that the two figures are
paired per variant rather than per range, and that "discounted" is decided at the currency's
precision so an identical number is never struck through.

Also the fixture for the `restale_catalog_prices_for_list_price` data ledger entry, which
exists because the additive migration backfilled `list_price_min = 0.0` — a number that
reads as "this product is free", not as "unknown".

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce -k ListPrice
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.ecommerce.migrations import restale_catalog_prices_for_list_price
from fullfinity.modules.ecommerce.routes._pricing import StorefrontPricing


async def _currency(code, symbol, rounding=0.01):
    Currency = get_model("Currency")
    existing = await Currency.filter(name=code).first()
    if existing:
        return existing
    return (await Currency.create(name=code, symbol=symbol, rounding=rounding))[0]


class TestListPriceIsCarriedAlongside(TestCase):
    """The pair reaches the card, from both the live path and the index."""

    async def setUp(self):
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")
        PricelistItem = get_model("PricelistItem")

        self.usd = await _currency("USD", "$")
        self.pricelist = (
            await Pricelist.create(name="List Price Test List", currency=self.usd.id)
        )[0]

        self.widget = (await Product.create(name="Strikethrough Widget", sale_price=100.0))[0]
        await PricelistItem.create(
            pricelist=self.pricelist.id,
            applied_on="All Products",
            rule_type="Discount",
            discount_pct=20.0,
        )

        self.CatalogPrice = get_model("CatalogPrice")
        await self.CatalogPrice.rebuild_pricelist(self.pricelist)

        from fullfinity.modules.ecommerce.routes.shop import EcommerceShopController

        self.controller = EcommerceShopController()
        self.pricelist = await Pricelist.filter(id=self.pricelist.id).first()

        row = await self.CatalogPrice.filter(
            pricelist=self.pricelist.id, product=self.widget.id
        ).first()
        self.company_id = row.company_id

    def _pricing(self):
        return StorefrontPricing(self.pricelist, self.usd, [self.pricelist])

    async def _products(self):
        return (
            await get_model("Product")
            .filter(id__in=[self.widget.id])
            .prefetch_related("variants")
            .all()
        )

    async def test_priced_returns_both_the_payable_and_the_list_figure(self):
        variant = await get_model("ProductVariant").filter(product=self.widget.id).first()

        payable, list_price = await self._pricing().priced(variant)

        self.assertEqual(payable, 80.0)
        self.assertEqual(list_price, 100.0, "the figure the discount was derived from was lost")

    async def test_the_card_range_carries_the_list_price_and_says_it_is_discounted(self):
        products = await self._products()

        display = await self.controller._card_price_ranges(
            products, self._pricing(), self.company_id
        )

        self.assertEqual(display[self.widget.id]["from"], 80.0)
        self.assertEqual(display[self.widget.id]["list_from"], 100.0)
        self.assertTrue(display[self.widget.id]["discounted"])

    async def test_the_index_stores_the_list_price_too(self):
        """A cached row has to be able to draw the same card as a live computation. Storing
        only the payable figure meant a fresh row could render no strikethrough at all, so
        an indexed catalogue and an unindexed one disagreed about whether there was a sale."""
        row = await self.CatalogPrice.filter(
            pricelist=self.pricelist.id, product=self.widget.id
        ).first()

        self.assertEqual(row.price_min, 80.0)
        self.assertEqual(row.list_price_min, 100.0)

    async def test_a_card_served_from_the_index_shows_the_same_pair_as_a_live_one(self):
        products = await self._products()
        pricing = self._pricing()

        from_index = await self.controller._card_price_ranges(products, pricing, self.company_id)
        live = await self.controller._card_price_range(products[0], pricing)

        self.assertEqual(from_index[self.widget.id]["from"], live["from"])
        self.assertEqual(from_index[self.widget.id]["list_from"], live["list_from"])
        self.assertEqual(from_index[self.widget.id]["discounted"], live["discounted"])


class TestListPricePairsWithTheCheapestVariant(TestCase):
    """`list_from` is the cheapest variant's OWN pre-discount price."""

    async def setUp(self):
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")
        PricelistItem = get_model("PricelistItem")

        self.usd = await _currency("USD", "$")
        self.pricelist = (
            await Pricelist.create(name="Uneven Discount List", currency=self.usd.id)
        )[0]

        # One product, two variants. A is heavily discounted (20 -> 10); B is cheaper at list
        # (12) but discounted by nothing. So the range minimum is A's 10, and the only honest
        # figure to strike through beside it is A's own 20 — never B's 12, which is the
        # minimum of the list prices and a number no variant ever cost.
        self.product = (await Product.create(name="Uneven Widget", sale_price=20.0))[0]
        variant_a = await get_model("ProductVariant").filter(product=self.product.id).first()

        await PricelistItem.create(
            pricelist=self.pricelist.id,
            applied_on="Variant",
            product_variant=variant_a.id,
            rule_type="Fixed Price",
            fixed_price=10.0,
        )
        self.variant_a = variant_a

        from fullfinity.modules.ecommerce.routes.shop import EcommerceShopController

        self.controller = EcommerceShopController()
        self.pricelist = await Pricelist.filter(id=self.pricelist.id).first()

    async def test_the_struck_figure_is_the_cheapest_variants_own_list_price(self):
        pricing = StorefrontPricing(self.pricelist, self.usd, [self.pricelist])
        product = (
            await get_model("Product")
            .filter(id=self.product.id)
            .prefetch_related("variants")
            .first()
        )

        display = await self.controller._card_price_range(product, pricing)

        self.assertEqual(display["from"], 10.0)
        self.assertEqual(
            display["list_from"],
            20.0,
            "the strikethrough showed a price no variant of this product ever carried",
        )


class TestDiscountedIsDecidedAtCurrencyPrecision(TestCase):
    """Striking through a figure identical to the one beside it reads as a bug."""

    async def setUp(self):
        self.usd = await _currency("USD", "$")

    def _pricing(self):
        return StorefrontPricing(None, self.usd, [])

    async def test_an_equal_pair_is_not_a_discount(self):
        self.assertFalse(self._pricing().is_discounted(50.0, 50.0))

    async def test_a_sub_cent_difference_is_not_a_discount(self):
        """Both render as "$50.00". A strikethrough over an identical string is noise."""
        self.assertFalse(self._pricing().is_discounted(49.999, 50.0))

    async def test_a_real_reduction_is_a_discount(self):
        self.assertTrue(self._pricing().is_discounted(45.0, 50.0))

    async def test_pricing_ABOVE_list_is_not_dressed_up_as_a_discount(self):
        """A surcharge pricelist is a legitimate thing to run. Presenting it as a saving
        would tell the shopper the opposite of what is happening."""
        self.assertFalse(self._pricing().is_discounted(60.0, 50.0))

    async def test_with_no_pricelist_the_pair_is_equal_and_nothing_is_discounted(self):
        """A storefront with no pricelist resolved still shows prices; it must not show
        every one of them as reduced from itself."""
        product = (await get_model("Product").create(name="Unpriced Probe", sale_price=30.0))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()

        payable, list_price = await self._pricing().priced(variant)

        self.assertEqual(payable, list_price)
        self.assertFalse(self._pricing().is_discounted(payable, list_price))


class TestListPriceIsStatedInTheShoppersCurrency(TestCase):
    """The struck-through figure is converted, not borrowed.

    `sale_price` is denominated in the PRODUCT's currency and a pricelist in its own, so the
    two differ the moment a storefront offers a second currency. Pairing them unconverted
    struck through the dollar list price with a euro sign in front of it — "€450,00" for a
    product that had never been sold at €450.

    Note what is converted and what is not. The PAYABLE price is never rate-derived: it is
    authored on a pricelist, because a converted price is a price nobody set. This is the
    reference figure the saving is measured against, which is a comparison rather than
    something anyone is charged — and converting it is the only way to state the comparison.
    Where no converter is registered there is no honest figure, and the pair collapses to
    "not discounted" rather than to a wrong number.
    """

    async def setUp(self):
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")
        PricelistItem = get_model("PricelistItem")

        self.usd = await _currency("USD", "$")
        self.eur = await _currency("EUR", "€")

        # The product is priced in USD; the pricelist sells in EUR.
        self.product = (await Product.create(name="Cross Currency Widget", sale_price=450.0))[0]
        await self.product.update(currency=self.usd.id)

        self.eur_list = (
            await Pricelist.create(name="Euro List", currency=self.eur.id)
        )[0]
        await PricelistItem.create(
            pricelist=self.eur_list.id,
            applied_on="All Products",
            rule_type="Discount",
            discount_pct=15.0,
        )
        self.eur_list = await Pricelist.filter(id=self.eur_list.id).first()

        from fullfinity.modules.ecommerce.routes.shop import EcommerceShopController

        self.controller = EcommerceShopController()

    async def _display_on_euro_list(self):
        pricing = StorefrontPricing(self.eur_list, self.eur, [self.eur_list])
        product = (
            await get_model("Product")
            .filter(id=self.product.id)
            .prefetch_related("variants")
            .first()
        )
        return await self.controller._card_price_range(product, pricing)

    async def test_the_list_price_is_converted_into_the_shoppers_currency(self):
        """A rate-converted "was" figure is stated in euros — not the raw dollar amount.

        Patched rather than driven through seeded `CurrencyRate` rows on purpose: this pins
        OUR contract with the converter seam (we ask, and we render what it returns), not
        invoicing's rate resolution, which has its own tests and its own failure modes.
        """
        from unittest.mock import patch

        # 1 USD = 0.9 EUR. The rate has to leave the converted list price ABOVE the payable
        # one or there is no reduction to draw: the euro list sells at 382.50, so a rate that
        # converted 450 USD down to, say, 225 EUR would describe a SURCHARGE, and
        # `is_discounted` would rightly refuse to dress it as a saving.
        async def _at_0_9(amount, *args, **kwargs):
            return amount * 0.9

        with patch(
            "fullfinity.modules.ecommerce.routes._pricing.convert_currency", new=_at_0_9
        ):
            display = await self._display_on_euro_list()

        self.assertAlmostEqual(
            display["list_from"],
            405.0,
            places=2,
            msg="the dollar list price reached the card unconverted, so the shopper would be "
            "shown a euro sign in front of a dollar amount",
        )
        self.assertTrue(display["discounted"])

    async def test_without_a_converter_it_degrades_to_no_discount_not_a_wrong_number(self):
        """The fallback is silence, never a figure in the wrong currency.

        `convert_currency` returns None when no converter is registered at all — a database
        without invoicing. There is then no honest euro figure, so the pair collapses and the
        shopper simply sees the one price that is actually theirs.
        """
        from unittest.mock import patch

        async def _none(*args, **kwargs):
            return None

        with patch(
            "fullfinity.modules.ecommerce.routes._pricing.convert_currency", new=_none
        ):
            display = await self._display_on_euro_list()

        self.assertFalse(display["discounted"])
        self.assertEqual(
            display["list_from"],
            display["from"],
            "an unconvertible list price must collapse to the payable price rather than being "
            "carried through for a template to render in the wrong currency",
        )

    async def test_the_strikethrough_returns_when_the_currencies_match(self):
        """The guard is about currency, not about suppressing discounts generally."""
        Pricelist = get_model("Pricelist")
        PricelistItem = get_model("PricelistItem")

        usd_list = (await Pricelist.create(name="Dollar List", currency=self.usd.id))[0]
        await PricelistItem.create(
            pricelist=usd_list.id,
            applied_on="All Products",
            rule_type="Discount",
            discount_pct=15.0,
        )
        usd_list = await Pricelist.filter(id=usd_list.id).first()

        pricing = StorefrontPricing(usd_list, self.usd, [usd_list])
        product = (
            await get_model("Product")
            .filter(id=self.product.id)
            .prefetch_related("variants")
            .first()
        )

        display = await self.controller._card_price_range(product, pricing)

        self.assertTrue(display["discounted"])
        self.assertEqual(display["from"], 382.5)
        self.assertEqual(display["list_from"], 450.0)


class TestRestaleCatalogPricesMigration(TestCase):
    """Fixture for ledger entry 4."""

    async def setUp(self):
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")

        self.usd = await _currency("USD", "$")
        self.pricelist = (
            await Pricelist.create(name="Restale Test List", currency=self.usd.id)
        )[0]
        self.product = (await Product.create(name="Restale Probe", sale_price=10.0))[0]

        self.CatalogPrice = get_model("CatalogPrice")
        await self.CatalogPrice.rebuild_pricelist(self.pricelist)

    async def _row(self):
        return await self.CatalogPrice.filter(
            pricelist=self.pricelist.id, product=self.product.id
        ).first()

    async def _stored_stale(self):
        """Read the column, not the record. The hook writes raw SQL (one statement, no
        per-record logic), so a record already in the ORM's cache still reports the value it
        was loaded with — asserting through it would pass whether or not the hook ran."""
        row = await self._row()
        return await self.env.conn.fetchval(
            f"SELECT stale FROM {self.CatalogPrice._table_name} WHERE id = $1", row.id
        )

    async def _forge_pre_migration_row(self):
        """Put the row back the way the additive migration left it: a real cached price with
        the new column at its backfilled default, which reads as "undiscounted from zero"."""
        row = await self._row()
        await self.env.conn.execute(
            f"UPDATE {self.CatalogPrice._table_name} "
            f"SET stale = FALSE, list_price_min = 0.0 WHERE id = $1",
            row.id,
        )

    async def test_a_backfilled_row_is_flagged_for_recomputation(self):
        await self._forge_pre_migration_row()

        await restale_catalog_prices_for_list_price(self.env)

        self.assertTrue(
            await self._stored_stale(),
            "a row carrying the backfilled list price of 0.0 was left to serve cards, where "
            "it would render as never discounted",
        )

    async def test_a_flagged_row_is_repaired_on_the_next_read_not_the_next_cron(self):
        """The reason marking stale is the whole repair: the reader treats a stale row as
        absent, computes live, and writes it back on the way past."""
        await self._forge_pre_migration_row()
        await restale_catalog_prices_for_list_price(self.env)

        await self.CatalogPrice.refresh_stale()

        row = await self._row()
        self.assertFalse(row.stale)
        self.assertEqual(row.list_price_min, 10.0)

    async def test_running_it_twice_changes_nothing_further(self):
        """Replay has to be a no-op, and the input to replay is a pre-migration row — the
        state the additive backfill left behind, not a freshly rebuilt one."""
        await self._forge_pre_migration_row()

        await restale_catalog_prices_for_list_price(self.env)
        once = await self._stored_stale()
        await restale_catalog_prices_for_list_price(self.env)

        self.assertTrue(once)
        self.assertEqual(await self._stored_stale(), once)
