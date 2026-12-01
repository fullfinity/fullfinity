# SPDX-License-Identifier: Apache-2.0
"""A product's Manufacturing Orders count is right per product, and costs one query per PAGE.

It used to run a count per product — a product list paid one query per row, and since the
count reads through the variant, each of those also settled the variant table's pending
writes first. Now one grouped query answers the whole page; this pins both the numbers and
that the query does not multiply with the rows.
"""

from fullfinity.engine.base import get_model

from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase


class TestProductMoCount(MRPTestBase):
    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")

        self.second_product = await Product.create(
            name="Second Finished Good", track_inventory=True, company=self.company
        )
        self.second_variant = await ProductVariant.filter(
            product=self.second_product, active=True
        ).first()
        self.second_bom = await Bom.create(product=self.second_product, quantity=1.0)

        await self._create_mo(quantity=1.0)
        await self._create_mo(quantity=2.0)
        await self._create_mo(
            quantity=1.0, product_variant=self.second_variant, bom=self.second_bom
        )

    async def _read_counts(self):
        Product = get_model("Product")
        ids = [
            self.finished_product.id,
            self.second_product.id,
            self.comp_a_product.id,
            self.comp_b_product.id,
        ]
        products = await Product.filter(id__in=ids).with_fields("id", "mo_count").all()
        return {product.id: product.mo_count for product in products}

    async def test_each_product_counts_only_its_own_orders(self):
        counts = await self._read_counts()
        self.assertEqual(counts[self.finished_product.id], 2)
        self.assertEqual(counts[self.second_product.id], 1)
        self.assertEqual(counts[self.comp_a_product.id], 0, "no orders is zero, not blank")
        self.assertEqual(counts[self.comp_b_product.id], 0)

    async def test_one_count_query_for_the_whole_page(self):
        async with self.count_queries() as statements:
            await self._read_counts()

        counting = [
            statement
            for statement in statements
            if statement.startswith("SELECT") and "FROM manufacturingorder" in statement
        ]
        self.assertEqual(
            len(counting),
            1,
            "four products must share one count, not one each:\n" + "\n".join(counting),
        )
