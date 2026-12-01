# SPDX-License-Identifier: Apache-2.0
"""Fixture for the product `data` ledger entry: non-stocked products become services."""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.product.migrations import non_stocked_products_are_services


class SupplyTypeMigrationTest(TestCase):
    async def test_a_product_without_stock_becomes_a_service(self):
        Product = get_model("Product")
        service = (await Product.create(name="Support Hour", track_inventory=False))[0]
        stocked = (await Product.create(name="Widget", track_inventory=True))[0]
        # As the additive migration leaves them: every existing product on the default.
        await Product.update([service, stocked], supply_type="Goods")

        await non_stocked_products_are_services(self.env)

        self.assertEqual((await Product.filter(id=service.id).first()).supply_type, "Services")
        self.assertEqual((await Product.filter(id=stocked.id).first()).supply_type, "Goods")

    async def test_a_new_product_defaults_to_goods(self):
        product = (await get_model("Product").create(name="Bolt"))[0]
        self.assertEqual(product.supply_type, "Goods")
