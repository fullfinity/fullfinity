# SPDX-License-Identifier: Apache-2.0
"""Deleting a product's last variant reindexes nothing — the product went with it.

The catalogue price index is refreshed from the variant delete hook, off the owning
product captured before the rows go. But deleting a product's LAST variant deletes the
(now variant-less) template too, so by the time the hook refreshes, the product it is
holding may no longer exist — and writing an index row against a deleted product is
refused outright, which turned an ordinary "delete this product" into an error.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce -k VariantDeleteReindex
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestVariantDeleteReindex(TestCase):
    async def test_deleting_the_last_variant_deletes_the_template_without_error(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        product = (await Product.create(name=f"Reindex Solo {uuid.uuid4().hex[:6]}", sale_price=25.0))[0]
        variant = await ProductVariant.filter(product=product.id).first()
        self.assertIsNotNone(variant)

        await variant.delete()

        self.assertIsNone(await Product.filter(id=product.id).first())
        self.assertIsNone(await ProductVariant.filter(id=variant.id).first())
