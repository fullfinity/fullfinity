# SPDX-License-Identifier: Apache-2.0
"""A product's variants follow its attribute lines with no button to press.

Every way of giving a product attribute values must leave it with one variant per
combination and no active attribute-less default beside them: adding the lines, switching
variants on after the lines exist, creating the product with its lines in one save, and
duplicating it. Duplicate and the switch each used to leave a single default variant until
someone pressed Generate Variants, which only the Inventory app showed.

Run: ./fullfinity-server -c config.yaml test --module product -k test_variant_generation
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestVariantGeneration(TestCase):
    async def setUp(self):
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        sfx = uuid.uuid4().hex[:6]
        self.sfx = sfx
        self.colour = (await Attribute.create(name=f"Colour {sfx}", default_create_variant="Always"))[0]
        self.size = (await Attribute.create(name=f"Size {sfx}", default_create_variant="Always"))[0]
        self.red = (await Value.create(attribute=self.colour, name="Red"))[0]
        self.blue = (await Value.create(attribute=self.colour, name="Blue"))[0]
        self.small = (await Value.create(attribute=self.size, name="Small"))[0]
        self.large = (await Value.create(attribute=self.size, name="Large"))[0]

    def _line_commands(self):
        return [
            ["create", {"attribute": self.colour.id, "value_ids": [["link", [self.red.id, self.blue.id]]]}],
            ["create", {"attribute": self.size.id, "value_ids": [["link", [self.small.id, self.large.id]]]}],
        ]

    async def _combinations(self, product):
        """The value sets of the product's ACTIVE variants — an attribute-less default
        shows up as an empty set, which is exactly what must not be there."""
        variants = (
            await get_model("ProductVariant")
            .filter(product=product.id)
            .prefetch_related("attribute_values")
            .all()
        )
        return sorted(sorted(v.name for v in variant.attribute_values) for variant in variants)

    def _full_matrix(self):
        return sorted(
            sorted([c, s]) for c in ("Red", "Blue") for s in ("Small", "Large")
        )

    async def test_created_with_lines_in_one_save(self):
        product = (
            await get_model("Product").create(
                name=f"Shirt {self.sfx}", has_variants=True, attribute_lines=self._line_commands()
            )
        )[0]
        self.assertEqual(await self._combinations(product), self._full_matrix())

    async def test_switching_variants_on_builds_them(self):
        product = (
            await get_model("Product").create(name=f"Shirt {self.sfx}", attribute_lines=self._line_commands())
        )[0]
        # Off: the lines are there and the product still sells as one item.
        self.assertEqual(await self._combinations(product), [[]])

        await product.update(has_variants=True)
        self.assertEqual(await self._combinations(product), self._full_matrix())

    async def test_duplicate_builds_the_copys_variants(self):
        Product = get_model("Product")
        original = (
            await Product.create(
                name=f"Shirt {self.sfx}", has_variants=True, attribute_lines=self._line_commands()
            )
        )[0]

        copy = await original.clone()

        self.assertNotEqual(copy.id, original.id)
        self.assertEqual(await self._combinations(copy), self._full_matrix())
        # The copy has variants of its own; the original's are untouched.
        self.assertEqual(await self._combinations(original), self._full_matrix())
        copy_ids = {v.id for v in await get_model("ProductVariant").filter(product=copy.id).all()}
        original_ids = {v.id for v in await get_model("ProductVariant").filter(product=original.id).all()}
        self.assertFalse(copy_ids & original_ids)


class TestDemoVariantProducts(TestCase):
    """The demo seeds these products' variants by hand, then switches variants on. That
    switch must find every combination already there: no variant created, none archived."""

    SEEDED = (
        "demo_product_wireless_charger",
        "demo_product_monitor_arm",
        "demo_product_standing_desk",
        "demo_product_ergo_chair",
    )

    async def test_demo_products_have_variants_on_and_only_the_seeded_ones(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        products = await Product.filter(identifier__in=list(self.SEEDED)).all()
        if not products:
            self.skipTest("demo data is not loaded")
        self.assertEqual({p.identifier for p in products}, set(self.SEEDED))

        for product in products:
            self.assertTrue(product.has_variants, product.identifier)
            variants = (
                await ProductVariant.filter(product=product.id)
                .include_archived()
                .prefetch_related("attribute_values")
                .all()
            )
            # Every variant row is a seeded one: active, and carrying its values. A sync
            # that ran after only the first line would have archived them and minted
            # one-value variants beside them.
            self.assertTrue(all(v.active for v in variants), product.identifier)
            self.assertTrue(all(v.attribute_values for v in variants), product.identifier)
            if product.identifier == "demo_product_wireless_charger":
                self.assertEqual(len(variants), 4)  # Colour × Wattage, 2 × 2
