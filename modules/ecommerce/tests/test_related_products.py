# SPDX-License-Identifier: Apache-2.0
"""Related products on the storefront.

Two sources, and the order between them is the whole design: what the merchant curated
(``optional_products``, the cross-sell they already maintain for quoting) comes first, and the
same shop category fills the rest. Curated-only would leave the section empty on every product
until someone did the work; category-only would ignore work they had already done.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce -k RelatedProducts
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class RelatedProductsBase(TestCase):
    _seq = 0

    async def _product(self, name=None, published=True, category=None):
        Product = get_model("Product")
        RelatedProductsBase._seq += 1
        n = RelatedProductsBase._seq
        vals = {
            "name": name or f"Related Probe {n}",
            "website_published": published,
            "sale_allowed": True,
        }
        product = (await Product.create([vals]))[0]
        if category:
            await product.update(ecommerce_categories=[["link", [category.id]]])
        return product

    async def _category(self, name=None):
        EcommerceCategory = get_model("EcommerceCategory")
        RelatedProductsBase._seq += 1
        n = RelatedProductsBase._seq
        return (
            await EcommerceCategory.create(
                [{"name": name or f"Related Category {n}", "slug": f"related-category-{n}"}]
            )
        )[0]

    async def _variant_of(self, product):
        return await get_model("ProductVariant").filter(product=product.id).first()


class TestCuratedRelatedProducts(RelatedProductsBase):
    async def test_curated_cross_sell_is_used(self):
        product = await self._product()
        cross_sell = await self._product(name="Curated Cross-Sell")
        variant = await self._variant_of(cross_sell)
        if not variant:
            self.skipTest("product variant not generated")

        await product.update(optional_products=[["link", [variant.id]]])

        related = await product.related_products()

        self.assertIn(cross_sell.id, [p.id for p in related])

    async def test_curation_comes_before_the_category_fallback(self):
        category = await self._category()
        product = await self._product(category=category)
        neighbour = await self._product(name="Category Neighbour", category=category)
        cross_sell = await self._product(name="Curated First")
        variant = await self._variant_of(cross_sell)
        if not variant:
            self.skipTest("product variant not generated")

        await product.update(optional_products=[["link", [variant.id]]])

        related = await product.related_products()
        ids = [p.id for p in related]

        self.assertEqual(ids[0], cross_sell.id, "the merchant's own choice leads")
        self.assertIn(neighbour.id, ids, "the category still fills the rest")

    async def test_an_unpublished_curated_product_is_not_shown(self):
        """Curation is not a way onto the storefront — publishing is."""
        product = await self._product()
        hidden = await self._product(name="Hidden Cross-Sell", published=False)
        variant = await self._variant_of(hidden)
        if not variant:
            self.skipTest("product variant not generated")

        await product.update(optional_products=[["link", [variant.id]]])

        related = await product.related_products()

        self.assertNotIn(hidden.id, [p.id for p in related])


class TestCategoryFallback(RelatedProductsBase):
    async def test_same_category_products_fill_an_uncurated_product(self):
        category = await self._category()
        product = await self._product(category=category)
        neighbour = await self._product(name="Neighbour", category=category)

        related = await product.related_products()

        self.assertIn(neighbour.id, [p.id for p in related])

    async def test_never_returns_the_product_itself(self):
        category = await self._category()
        product = await self._product(category=category)
        await self._product(name="Neighbour", category=category)

        related = await product.related_products()

        self.assertNotIn(product.id, [p.id for p in related])

    async def test_no_duplicates_when_a_product_shares_two_categories(self):
        """A product in two of this product's categories is one suggestion, not two."""
        first = await self._category()
        second = await self._category()
        product = await self._product(category=first)
        await product.update(ecommerce_categories=[["link", [second.id]]])

        neighbour = await self._product(name="Two Category Neighbour", category=first)
        await neighbour.update(ecommerce_categories=[["link", [second.id]]])

        related = await product.related_products()
        ids = [p.id for p in related]

        self.assertEqual(ids.count(neighbour.id), 1)

    async def test_an_uncategorised_uncurated_product_returns_nothing(self):
        """Nothing to say is better than something irrelevant — the section then renders nothing."""
        product = await self._product()

        related = await product.related_products()

        self.assertEqual(related, [])

    async def test_limit_is_honoured(self):
        category = await self._category()
        product = await self._product(category=category)
        for index in range(5):
            await self._product(name=f"Crowd {index}", category=category)

        related = await product.related_products(limit=3)

        self.assertEqual(len(related), 3)
