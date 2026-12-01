# SPDX-License-Identifier: Apache-2.0
"""Deleting the last variant cascades to its (orphan) template."""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestVariantDeleteCascade(TestCase):
    async def test_deleting_only_variant_deletes_template(self):
        # Every product auto-gets a default variant; deleting that sole variant leaves
        # a variant-less orphan template, so the template is deleted with it.
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        sfx = uuid.uuid4().hex[:6]
        product = await Product.create(name=f"Solo Product {sfx}")
        variant = await ProductVariant.filter(product=product.id).first()
        self.assertIsNotNone(variant)  # invariant: every product has ≥1 variant

        await variant.delete()

        self.assertIsNone(await Product.filter(id=product.id).first())
        self.assertIsNone(await ProductVariant.filter(id=variant.id).first())
