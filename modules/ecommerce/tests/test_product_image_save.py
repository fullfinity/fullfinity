# SPDX-License-Identifier: Apache-2.0
"""Adding an additional product image must save.

Two distinct failures met here, both reported from the app: the write path could not work
out which column points back at the product, and validation called a supplied image
missing because `File` converts asynchronously and is not in the row yet when the check
runs.

Run: ./fullfinity-server -c config.yaml test --module ecommerce -k product_image_save
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# filename;content_type;base64,data — the shape an upload arrives in.
_UPLOAD = "probe.png;image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="


class ProductImageSaveTest(TestCase):
    async def _product(self):
        product = await get_model("Product").filter().first()
        if product is None:
            self.skipTest("no product to attach an image to")
        return product

    async def test_an_image_row_saves_directly(self):
        product = await self._product()
        Image = get_model("ProductEcommerceImage")
        record = (await Image.create(product=product.id, image=_UPLOAD, alt_text="Probe"))[0]
        self.assertIsNotNone(record.id)

    async def test_adding_one_through_the_products_collection_saves(self):
        """The path the form takes: a create command on `additional_images`, whose child
        names its reverse `ecommerce_image_links` rather than the collection's own name."""
        product = await self._product()
        await product.update(
            additional_images=[["create", {"image": _UPLOAD, "alt_text": "Through parent"}]]
        )
        fresh = (
            await get_model("Product")
            .filter(id=product.id)
            .prefetch_related("additional_images")
            .first()
        )
        self.assertIn("Through parent", [i.alt_text for i in fresh.additional_images])
