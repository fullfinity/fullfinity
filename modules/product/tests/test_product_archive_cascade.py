# SPDX-License-Identifier: Apache-2.0
"""Archiving a product takes its variants with it, and unarchiving brings them back.

A variant is what a document actually references, so a product archived on its own would
keep every one of its variants in the pickers — the product would look withdrawn while
still being orderable. These pin both directions, including the part that is not a plain
mirror: coming back, only the combinations that are still valid return.

Run with:
    ./fullfinity-server -c config.yaml test --module product -k test_product_archive_cascade
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestProductArchiveCascade(TestCase):
    async def _variants(self, product, *, archived=False):
        ProductVariant = get_model("ProductVariant")
        query = ProductVariant.filter(product=product.id)
        if archived:
            query = query.include_archived()
        return await query.all()

    async def _with_attributes(self, name):
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")

        color = await ProductAttribute.create(name=f"Colour-{name}", default_create_variant="Always")
        red = await ProductAttributeValue.create(attribute=color, name="Red")
        blue = await ProductAttributeValue.create(attribute=color, name="Blue")
        product = await Product.create(
            name=name, track_inventory=False, sale_price=10.0, has_variants=True
        )
        await Line.create(
            product=product, attribute=color, value_ids=[["link", red.id], ["link", blue.id]]
        )
        return await Product.filter(id=product.id).first()

    async def test_archiving_a_simple_product_archives_its_variant(self):
        Product = get_model("Product")
        product = await Product.create(name="Archive Simple", track_inventory=False, sale_price=5.0)
        self.assertEqual(len(await self._variants(product[0])), 1)

        await product[0].update(active=False)

        self.assertEqual(await self._variants(product[0]), [])
        self.assertEqual(len(await self._variants(product[0], archived=True)), 1)

    async def test_unarchiving_a_simple_product_brings_its_variant_back(self):
        Product = get_model("Product")
        product = await Product.create(name="Restore Simple", track_inventory=False, sale_price=5.0)
        await product[0].update(active=False)

        await product[0].update(active=True)

        self.assertEqual(len(await self._variants(product[0])), 1)

    async def test_archiving_a_product_with_variants_archives_all_of_them(self):
        product = await self._with_attributes("Archive Tee")
        self.assertEqual(len(await self._variants(product)), 2)

        await product.update(active=False)

        self.assertEqual(await self._variants(product), [])

    async def test_unarchiving_restores_the_combinations_that_are_still_valid(self):
        product = await self._with_attributes("Restore Tee")
        await product.update(active=False)

        await product.update(active=True)

        live = await self._variants(product)
        self.assertEqual(len(live), 2)
        names = set()
        for variant in live:
            await variant.fetch_related("attribute_values")
            names.update(value.name for value in variant.attribute_values)
        self.assertEqual(names, {"Red", "Blue"})
