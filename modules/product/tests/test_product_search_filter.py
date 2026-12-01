# SPDX-License-Identifier: Apache-2.0
"""What a typed search term matches on a product — one definition, every searcher.

The storefront once wrote its own `name__icontains`, and a shopper who typed the code printed on
the carton was told the product did not exist while the same term found it instantly in the
back office. Now every searcher asks `Product.search_q` — built from the fields Product declares
searchable (name, SKU, barcode, and the variants' codes) — so they cannot drift.

These pin the definition itself rather than one caller's use of it.

Run with:
    ./fullfinity-server -c config.yaml test --module product -k SearchFilter
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestProductSearchFilter(TestCase):
    async def setUp(self):
        self.Product = get_model("Product")
        self.product = (
            await self.Product.create(
                name="Meridian Task Lamp",
                default_code="SD-LAMP-001",
                barcode="5901234123457",
            )
        )[0]
        variant = await get_model("ProductVariant").filter(product=self.product.id).first()
        # The code on the box is the VARIANT's, and it is deliberately unlike the product's:
        # a term that matched both would prove nothing about which one was searched.
        await variant.update(default_code="SD-LAMP-001-BRASS", barcode="4006381333931")

    async def _found(self, term):
        rows = await self.Product.filter(active=True).filter(
            self.Product.search_q(term)
        ).all()
        return {row.name for row in rows}

    async def test_the_name_still_matches(self):
        """The behaviour that already worked has to survive the other four being added."""
        self.assertIn("Meridian Task Lamp", await self._found("Meridian"))

    async def test_the_products_own_sku_matches(self):
        self.assertIn("Meridian Task Lamp", await self._found("SD-LAMP-001"))

    async def test_the_products_barcode_matches(self):
        self.assertIn("Meridian Task Lamp", await self._found("5901234123457"))

    async def test_a_variants_sku_resolves_to_its_product(self):
        """The carton carries the variant's code; the shopper needs the product's page, which
        is the one that can then offer them the choice of finish."""
        self.assertIn("Meridian Task Lamp", await self._found("SD-LAMP-001-BRASS"))

    async def test_a_variants_barcode_resolves_to_its_product(self):
        self.assertIn("Meridian Task Lamp", await self._found("4006381333931"))

    async def test_an_unrelated_term_matches_nothing(self):
        """A predicate this wide is only useful if it still discriminates."""
        self.assertNotIn("Meridian Task Lamp", await self._found("Zzyzx"))

    async def test_the_partial_code_a_shopper_actually_types_matches(self):
        """Codes get read off a label and typed in part. Punctuation separates words, so the
        part a shopper types from the middle of SD-LAMP-001 still starts a word of it."""
        self.assertIn("Meridian Task Lamp", await self._found("LAMP-001"))

    async def test_name_search_answers_the_same_way(self):
        """The picker and the storefront must not be able to drift apart: `name_search` is
        defined in terms of `search_q`, so a code found by one is found by the other."""
        results = await self.Product.name_search(term="SD-LAMP-001-BRASS")
        names = {row["name"] if isinstance(row, dict) else row.name for row in results}
        self.assertIn("Meridian Task Lamp", names)
