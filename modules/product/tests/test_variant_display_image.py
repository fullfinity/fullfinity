# SPDX-License-Identifier: Apache-2.0
"""A variant is shown with the product's image until it is given one of its own.

Generated variants carry no image, and the variant list and cards bound the stored `image`
directly, so every variant of a multi-variant product showed blank.
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

_PNG_A = "a.png;image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
_PNG_B = "b.png;image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


class TestVariantDisplayImage(TestCase):
    async def test_variant_without_an_image_shows_the_products(self):
        Product = get_model("Product")
        Variant = get_model("ProductVariant")
        sfx = uuid.uuid4().hex[:6]
        product = await Product.create(name=f"Imaged Product {sfx}", image=_PNG_A)
        bare = (await Variant.create(product=product.id, default_code=f"IMG1-{sfx}", ctx={"skip_variant_merge": True}))[0]
        own = (
            await Variant.create(
                product=product.id, default_code=f"IMG2-{sfx}", image=_PNG_B, ctx={"skip_variant_merge": True}
            )
        )[0]

        product = await Product.filter(id=product.id).first()
        self.assertTrue(product.image, "the product's image did not save")
        variants = {v.id: v for v in await Variant.filter(id__in=[bare.id, own.id]).all()}

        self.assertFalse(variants[bare.id].image)
        self.assertEqual(variants[bare.id].display_image, product.image)
        self.assertTrue(variants[own.id].display_image)
        self.assertEqual(variants[own.id].display_image, variants[own.id].image)
        self.assertNotEqual(variants[own.id].display_image, product.image)
