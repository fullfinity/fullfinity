# SPDX-License-Identifier: Apache-2.0
"""Fixture for the product `complex` ledger entry: ProductTag.color index -> hex."""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.product.migrations import product_tag_color_to_hex


class ProductTagColorToHexTest(TestCase):
    """A tag colour stored as a palette INDEX becomes the swatch's hex."""

    async def test_index_becomes_hex(self):
        async def make():
            return (await get_model("ProductTag").create(name="Replay"))[0]

        await self.assert_palette_index_hook(product_tag_color_to_hex, "ProductTag", make)
