# SPDX-License-Identifier: Apache-2.0
"""A direct junction-row write must invalidate a parent's cached M2M relation.

Regression for the cache-coherence footgun: a parent record already in the identity
map carries its previously-fetched M2M list in `_fetched_fields`, so `fetch_related`
skips the re-query. Writing the junction row directly via `through_model.create(...)`
(instead of the supported `[["link", id]]` command) used to leave that stale list in
place. The engine now drops the parent's M2M cache on through-table create/delete.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestM2MThroughCacheCoherence(TestCase):
    async def test_direct_junction_create_invalidates_parent_cache(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        FkVariantAttributeValue = get_model("FkVariantAttributeValue")

        sfx = uuid.uuid4().hex[:6]
        product = await Product.create(name=f"M2M Cache {sfx}")
        variant = await ProductVariant.filter(product=product.id).first()
        self.assertIsNotNone(variant)

        attr = await ProductAttribute.create(name=f"Color {sfx}")
        value = await ProductAttributeValue.create(name=f"Red {sfx}", attribute=attr.id)

        # 1. Prime the cache: fetch the (empty) M2M so it is marked fetched.
        await variant.fetch_related("attribute_values")
        self.assertEqual(len(variant.attribute_values), 0)

        # 2. Insert the junction row DIRECTLY, bypassing the [["link", id]] command.
        await FkVariantAttributeValue.create(variant=variant.id, attribute_value=value.id)

        # 3. The SAME cached instance must now see the link, not the stale empty list.
        await variant.fetch_related("attribute_values")
        self.assertEqual(len(variant.attribute_values), 1)
        self.assertEqual(variant.attribute_values[0].id, value.id)

    async def test_direct_junction_delete_invalidates_parent_cache(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        FkVariantAttributeValue = get_model("FkVariantAttributeValue")

        sfx = uuid.uuid4().hex[:6]
        product = await Product.create(name=f"M2M Cache Del {sfx}")
        variant = await ProductVariant.filter(product=product.id).first()
        self.assertIsNotNone(variant)

        attr = await ProductAttribute.create(name=f"Size {sfx}")
        value = await ProductAttributeValue.create(name=f"Large {sfx}", attribute=attr.id)
        link = await FkVariantAttributeValue.create(variant=variant.id, attribute_value=value.id)

        # Prime the cache with the link present.
        await variant.fetch_related("attribute_values")
        self.assertEqual(len(variant.attribute_values), 1)

        # Delete the junction row directly.
        await link.delete()

        # The cached instance must reflect the removal, not the stale populated list.
        await variant.fetch_related("attribute_values")
        self.assertEqual(len(variant.attribute_values), 0)
