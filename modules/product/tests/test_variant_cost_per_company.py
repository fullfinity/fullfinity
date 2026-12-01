# SPDX-License-Identifier: Apache-2.0
"""A variant's cost is each company's own, like the product cost it overrides.

`ProductVariant.cost` was one shared figure while `Product.cost_price` is per company, and a
single-variant product copies its cost into its variant — so company A editing its cost wrote
the shared figure, which every company reads before its own product cost: company B's cost
(its standard, under Standard costing) changed with A's edit. The variant's cost is now
company-scoped and blank inherits the product's cost for that company.

Also the fixture for the `variant_cost_per_company` data migration.

Run with:
    ./fullfinity-server -c config.yaml test --module product -k test_variant_cost_per_company
"""

import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.product.migrations import variant_cost_per_company


class TestVariantCostPerCompany(TestCase):
    async def setUp(self):
        self.sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        Company = get_model("Company")
        self.a = (await Company.create(name=f"VCP A {self.sfx}", currency=usd.id))[0]
        self.b = (await Company.create(name=f"VCP B {self.sfx}", currency=usd.id))[0]

    async def _cost_as(self, company, variant):
        """(variant.cost, the cost the variant resolves to) as ``company`` reads them."""
        with as_company(company.id):
            own = await get_model("ProductVariant").filter(id=variant.id).first()
            return own.cost, float(await own.seed_cost())

    async def _product(self, a_cost, b_cost, attribute_values=0):
        Product = get_model("Product")
        product = (await Product.create(name=f"VCP {self.sfx} {attribute_values}"))[0]
        for company, cost in ((self.a, a_cost), (self.b, b_cost)):
            with as_company(company.id):
                record = await Product.filter(id=product.id).first()
                await record.update(cost_price=cost)
        return product

    async def test_single_variant_edit_in_one_company_leaves_the_other(self):
        product = await self._product(10.0, 20.0)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        self.assertEqual((await self._cost_as(self.a, variant))[1], 10.0)
        self.assertEqual((await self._cost_as(self.b, variant))[1], 20.0)

        # A edits the product's cost: the sync carries it to A's variant cost only.
        with as_company(self.a.id):
            record = await get_model("Product").filter(id=product.id).first()
            await record.update(cost_price=15.0)
        self.assertEqual((await self._cost_as(self.a, variant))[1], 15.0)
        self.assertEqual((await self._cost_as(self.b, variant))[1], 20.0)

        # A edits the variant's cost: same — and it reaches A's product cost, not B's.
        with as_company(self.a.id):
            own = await get_model("ProductVariant").filter(id=variant.id).first()
            await own.update(cost=17.0)
        self.assertEqual((await self._cost_as(self.a, variant))[1], 17.0)
        self.assertEqual((await self._cost_as(self.b, variant))[1], 20.0)
        for company, expected in ((self.a, 17.0), (self.b, 20.0)):
            with as_company(company.id):
                record = await get_model("Product").filter(id=product.id).first()
                self.assertEqual(float(record.cost_price), expected)

    async def test_multi_variant_override_in_one_company(self):
        product = await self._product(10.0, 20.0)
        ProductVariant = get_model("ProductVariant")
        first = await ProductVariant.filter(product=product.id).first()
        second = (await ProductVariant.create(product=product.id, default_code=f"VCP2-{self.sfx}", ctx={"skip_variant_merge": True}))[0]
        # Blank inherits each company's product cost.
        self.assertEqual(await self._cost_as(self.a, second), (None, 10.0))
        self.assertEqual(await self._cost_as(self.b, second), (None, 20.0))

        with as_company(self.a.id):
            own = await ProductVariant.filter(id=second.id).first()
            await own.update(cost=12.5)
        self.assertEqual(await self._cost_as(self.a, second), (12.5, 12.5))
        self.assertEqual(await self._cost_as(self.b, second), (None, 20.0))
        # The other variant is untouched in both.
        self.assertEqual((await self._cost_as(self.a, first))[1], 10.0)
        self.assertEqual((await self._cost_as(self.b, first))[1], 20.0)

    async def test_zero_is_a_cost(self):
        product = await self._product(10.0, 20.0)
        ProductVariant = get_model("ProductVariant")
        second = (await ProductVariant.create(product=product.id, default_code=f"VCP0-{self.sfx}", ctx={"skip_variant_merge": True}))[0]
        with as_company(self.a.id):
            own = await ProductVariant.filter(id=second.id).first()
            await own.update(cost=0.0)
        self.assertEqual(await self._cost_as(self.a, second), (0.0, 0.0))
        self.assertEqual(await self._cost_as(self.b, second), (None, 20.0))

    async def test_migration_drops_carried_zero_and_keeps_a_cost(self):
        """As the additive migration leaves an old shared column: {"false": value}."""
        product = await self._product(10.0, 20.0)
        ProductVariant = get_model("ProductVariant")
        zero = (await ProductVariant.create(product=product.id, default_code=f"VCPZ-{self.sfx}", ctx={"skip_variant_merge": True}))[0]
        kept = (await ProductVariant.create(product=product.id, default_code=f"VCPK-{self.sfx}", ctx={"skip_variant_merge": True}))[0]
        conn = self.env.conn
        await conn.execute("""UPDATE productvariant SET cost = '{"false": 0}'::jsonb WHERE id = $1""", zero.id)
        await conn.execute("""UPDATE productvariant SET cost = '{"false": 7.5}'::jsonb WHERE id = $1""", kept.id)

        await variant_cost_per_company(self.env)
        await variant_cost_per_company(self.env)  # replay changes nothing

        rows = dict(await conn.fetch(
            "SELECT id, cost FROM productvariant WHERE id = ANY($1)", [zero.id, kept.id]))
        import json
        as_map = {k: (json.loads(v) if isinstance(v, str) else v) for k, v in rows.items()}
        self.assertEqual(as_map[zero.id], {})
        self.assertEqual(as_map[kept.id], {"false": 7.5})
