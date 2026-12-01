# SPDX-License-Identifier: Apache-2.0
"""The catalogue's prices have a column, so SQL can sort, filter and bound by them.

A pricelist price is procedural — rules matched per variant, per quantity, per date — so
the shop's price slider, its min/max filter and its price sort had no column to work over
and read the stored `sale_price` instead. A shopper on a discounting list was sorted by
prices they were never shown.

`CatalogPrice` is that column. These tests pin the two halves that matter: the index says
what the live computation says, and the grid uses it. Plus the safety property the design
turns on — a row that has gone stale is never SHOWN, only ever mis-sorted — because that is
what makes a missed invalidation a cosmetic bug instead of a wrong price.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce -k CatalogPrice
"""

from datetime import date, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


async def _currency(code, symbol):
    Currency = get_model("Currency")
    existing = await Currency.filter(name=code).first()
    if existing:
        return existing
    return (await Currency.create(name=code, symbol=symbol, rounding=0.01))[0]


class TestCatalogPriceIndex(TestCase):
    async def setUp(self):
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")

        self.usd = await _currency("USD", "$")
        self.pricelist = (
            await Pricelist.create(name="Index Test List", currency=self.usd.id)
        )[0]

        self.cheap = (await Product.create(name="Index Cheap Widget", sale_price=90.0))[0]
        self.dear = (await Product.create(name="Index Dear Widget", sale_price=100.0))[0]
        self.dear_variant = await get_model("ProductVariant").filter(
            product=self.dear.id
        ).first()

        self.CatalogPrice = get_model("CatalogPrice")

    async def _row(self, product):
        return await self.CatalogPrice.filter(
            pricelist=self.pricelist.id, product=product.id
        ).first()

    # --- the index exists and agrees with the live computation ------------------------

    async def test_creating_a_product_indexes_it_immediately(self):
        """Not "eventually": the price-sorted grid is DRIVEN off the index, so a product
        with no row would be missing from the listing, not merely mispriced."""
        row = await self._row(self.cheap)

        self.assertIsNotNone(row)
        self.assertEqual(row.price_min, 90.0)
        self.assertFalse(row.stale)

    async def test_indexed_price_equals_the_live_pricelist_price(self):
        await get_model("PricelistItem").create(
            pricelist=self.pricelist.id,
            applied_on="All Products",
            rule_type="Discount",
            discount_pct=25.0,
        )
        await self.CatalogPrice.rebuild_pricelist(self.pricelist)

        row = await self._row(self.dear)
        live = await self.pricelist.get_product_price(self.dear_variant, 1.0)

        self.assertEqual(row.price_min, live)
        self.assertEqual(row.price_min, 75.0)

    async def test_a_price_edit_reindexes_that_product_synchronously(self):
        await self.cheap.update(sale_price=42.0)

        row = await self._row(self.cheap)
        self.assertEqual(row.price_min, 42.0)
        self.assertFalse(row.stale)

    # --- invalidation -----------------------------------------------------------------

    async def test_a_rule_edit_marks_the_whole_pricelist_stale(self):
        """One "All Products" rule can reprice the catalogue, so the save flags rather than
        recomputes — making a merchant's save wait on every product is not the trade."""
        await get_model("PricelistItem").create(
            pricelist=self.pricelist.id,
            applied_on="All Products",
            rule_type="Discount",
            discount_pct=10.0,
        )

        rows = await self.CatalogPrice.filter(pricelist=self.pricelist.id).all()
        self.assertTrue(rows)
        self.assertTrue(all(row.stale for row in rows))

    async def test_refresh_stale_repairs_what_was_flagged(self):
        await get_model("PricelistItem").create(
            pricelist=self.pricelist.id,
            applied_on="All Products",
            rule_type="Discount",
            discount_pct=10.0,
        )
        await self.CatalogPrice.refresh_stale()

        row = await self._row(self.dear)
        self.assertFalse(row.stale)
        self.assertEqual(row.price_min, 90.0)

    async def test_a_dated_rule_makes_the_pricelist_date_sensitive(self):
        """Prices on a list with dated rules are answers for a particular DAY, so an
        indexed row stops being evidence at midnight even though nothing was written."""
        await get_model("PricelistItem").create(
            pricelist=self.pricelist.id,
            applied_on="All Products",
            rule_type="Discount",
            discount_pct=10.0,
            date_end=date.today() + timedelta(days=3),
        )

        refreshed = await get_model("Pricelist").filter(id=self.pricelist.id).first()
        self.assertTrue(refreshed.date_sensitive)

    # --- the safety property: stale is never SHOWN -------------------------------------

    async def test_a_stale_row_is_not_fresh(self):
        row = await self._row(self.dear)
        self.assertTrue(await row.is_fresh(date_sensitive=False))

        await row.update(stale=True)
        self.assertFalse(await row.is_fresh(date_sensitive=False))

    async def test_yesterdays_row_is_not_fresh_for_a_dated_pricelist(self):
        row = await self._row(self.dear)
        await row.update(stale=False, computed_on=date.today() - timedelta(days=1))

        self.assertTrue(await row.is_fresh(date_sensitive=False))
        self.assertFalse(await row.is_fresh(date_sensitive=True))


class TestCatalogPriceDrivesTheGrid(TestCase):
    """The point of the column: the grid sorts, filters and scales by the shown price."""

    async def setUp(self):
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")
        PricelistItem = get_model("PricelistItem")

        self.usd = await _currency("USD", "$")
        self.pricelist = (
            await Pricelist.create(name="Grid Test List", currency=self.usd.id)
        )[0]

        # List order is B(90) then A(100). The pricelist puts A at 50, so the ORDER a
        # shopper should see is A then B — the exact case the old `sale_price` sort got
        # backwards while displaying the pricelist figures beside it.
        self.a = (await Product.create(name="Grid Product A", sale_price=100.0))[0]
        self.b = (await Product.create(name="Grid Product B", sale_price=90.0))[0]
        a_variant = await get_model("ProductVariant").filter(product=self.a.id).first()

        await PricelistItem.create(
            pricelist=self.pricelist.id,
            applied_on="Variant",
            product_variant=a_variant.id,
            rule_type="Fixed Price",
            fixed_price=50.0,
        )

        self.CatalogPrice = get_model("CatalogPrice")
        await self.CatalogPrice.rebuild_pricelist(self.pricelist)

        from fullfinity.modules.ecommerce.routes.shop import EcommerceShopController

        self.controller = EcommerceShopController()
        self.pricelist = await Pricelist.filter(id=self.pricelist.id).first()

        # The index is keyed by company because `sale_price` is company-scoped, and the
        # builder indexes under the companies the storefront actually sells as. Read the
        # key back rather than assuming one, so this asserts against the rows that exist.
        row = await self.CatalogPrice.filter(
            pricelist=self.pricelist.id, product=self.a.id
        ).first()
        self.company_id = row.company_id

    def _our_products(self, products):
        wanted = {self.a.id, self.b.id}
        return [p.id for p in products if p.id in wanted]

    def _pricing(self):
        """A real `StorefrontPricing`, not a stub — the grid helpers call `.price()` on it
        for the live fallback, so a stub with only `.pricelist` tests a different object."""
        from fullfinity.modules.ecommerce.routes._pricing import StorefrontPricing

        return StorefrontPricing(self.pricelist, self.usd, [self.pricelist])

    async def test_price_sort_follows_the_pricelist_not_the_list_price(self):
        Product = get_model("Product")
        query = Product.filter(id__in=[self.a.id, self.b.id])

        ordered = await self.controller._price_ordered_page(
            query, self.pricelist, self.company_id, descending=False, limit=10, offset=0
        )

        self.assertEqual(
            self._our_products(ordered),
            [self.a.id, self.b.id],
            "sorted by the stored list price (B 90 before A 100) instead of the price the "
            "shopper is shown (A 50 before B 90)",
        )

    async def test_price_sort_descending_reverses_it(self):
        Product = get_model("Product")
        query = Product.filter(id__in=[self.a.id, self.b.id])

        ordered = await self.controller._price_ordered_page(
            query, self.pricelist, self.company_id, descending=True, limit=10, offset=0
        )

        self.assertEqual(self._our_products(ordered), [self.b.id, self.a.id])

    async def test_price_filter_uses_the_shown_price(self):
        """A shopper capping at 60 must get the product THEY can buy for 50, and must not
        get it excluded because its list price is 100."""
        ids = await self.controller._products_in_price_range(
            self.pricelist, self.company_id, None, "60"
        )

        self.assertIn(self.a.id, ids)
        self.assertNotIn(self.b.id, ids)

    async def test_slider_bounds_come_from_the_shown_prices(self):
        Product = get_model("Product")
        base = Product.filter(id__in=[self.a.id, self.b.id])

        low, high = await self.controller._price_bounds(
            base, self.pricelist, self.company_id, is_internal_user=True
        )

        self.assertLessEqual(low, 50.0)
        self.assertGreaterEqual(high, 90.0)

    async def test_an_unindexed_pricelist_is_refused_rather_than_trusted(self):
        """An incomplete index would not merely mis-sort the grid — the price-sorted path
        is driven off it, so unindexed products would vanish from the listing. Better to
        fall back to list-price ordering than to show a shopper a catalogue with holes."""
        from fullfinity.modules.ecommerce.routes._pricing import StorefrontPricing

        Pricelist = get_model("Pricelist")
        fresh = (await Pricelist.create(name="Never Built List", currency=self.usd.id))[0]
        never_built = StorefrontPricing(fresh, self.usd, [fresh])

        self.assertIsNone(
            await self.controller._indexed_pricelist(never_built, self.company_id)
        )
        self.assertIsNotNone(
            await self.controller._indexed_pricelist(self._pricing(), self.company_id)
        )

    async def test_a_company_with_no_index_rows_is_refused(self):
        """`catalog_indexed` is a property of the LIST; the rows are per company. A
        storefront selling as a company the builder has not covered would otherwise pass
        the flag check and match no rows — an empty shop, not a mis-scaled slider."""
        Company = get_model("Company")
        stranger = (
            await Company.create(name="Uncovered Co", identifier="uncovered_co", currency=self.usd.id)
        )[0]

        self.assertIsNone(
            await self.controller._indexed_pricelist(self._pricing(), stranger.id)
        )

    async def test_cards_read_the_index_but_fall_back_when_it_is_stale(self):
        """The safety property. A stale row must never reach a card — it is repaired on the
        way past instead — so a missed invalidation costs ordering, never a wrong price."""
        row = await self.CatalogPrice.filter(
            pricelist=self.pricelist.id, product=self.a.id
        ).first()
        await row.update(stale=True, price_min=1.0, price_max=1.0)

        products = await get_model("Product").filter(id__in=[self.a.id]).prefetch_related("variants").all()
        display = await self.controller._card_price_ranges(
            products, self._pricing(), self.company_id
        )

        self.assertEqual(display[self.a.id]["from"], 50.0, "a stale row was shown to a shopper")

        repaired = await self.CatalogPrice.filter(
            pricelist=self.pricelist.id, product=self.a.id
        ).first()
        self.assertFalse(repaired.stale, "the page that noticed the staleness did not repair it")
        self.assertEqual(repaired.price_min, 50.0)
