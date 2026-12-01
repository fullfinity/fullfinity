# SPDX-License-Identifier: Apache-2.0
"""An attribute value's surcharge is part of every price that carries it.

`price_extra` ("XL" +3, "Red" +5) is summed into a variant's list price, which every
pricelist rule then derives from — so editing one value silently moves the price of every
variant wearing it. Without this the catalogue index would keep serving the old number to
the sorter and the slider.

Products are refreshed here rather than merely flagged: an attribute value is worn by a
bounded set of variants, and a merchant who has just changed a surcharge is the one person
most likely to look at the grid immediately afterwards.
"""

from fullfinity.engine.base import *


class ProductAttributeValueEcommerce(Model):
    """Extends ProductAttributeValue to keep the catalogue index honest."""

    __inherit__ = "ProductAttributeValue"

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "price_extra" not in vals:
            return result

        CatalogPrice = get_model("CatalogPrice")
        Product = get_model("Product")

        product_ids = set()
        for record in records:
            await record.fetch_related("variants")
            for variant in record.variants or []:
                if variant.product_id:
                    product_ids.add(variant.product_id)

        for product_id in product_ids:
            product = await Product.filter(id=product_id).first()
            if product is not None:
                await CatalogPrice.refresh_product(product)
        return result
