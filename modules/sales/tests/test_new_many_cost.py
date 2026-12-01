# SPDX-License-Identifier: Apache-2.0
"""What building many lines one at a time costs, against building them together.

An effect that expands a template creates its lines either with `new()` per line or with
`new_many()` for all of them. The records are the same; what differs is what every LATER
load on them costs — each line's own effect reading its product, unit and taxes. Built one
at a time, each line is a set of its own and loads them again for itself; built together,
the first load serves every line. This measures both on the same 40 lines.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k new_many_cost
"""

import time
import uuid

from fullfinity.engine.Q import Q
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestNewManyCost(TestCase):
    LINES = 40

    @classmethod
    async def setUpClass(cls):
        unique = uuid.uuid4().hex[:6]
        Product = get_model("Product")
        Tax = get_model("Tax")
        tax = await Tax.filter(Q(applies_on="Sale") | Q(applies_on="Both")).first()
        if not tax:
            tax = await Tax.create(name=f"New Many Tax {unique}", rate=15.0, applies_on="Both")
        customer = await get_model("Contact").create(
            name=f"New Many Customer {unique}", is_customer=True
        )
        cls.order = await get_model("SaleOrder").create(contact=customer)
        cls.vals = []
        for index in range(cls.LINES):
            product = await Product.create(
                name=f"New Many P{index} {unique}", default_code=f"NM{index}{unique}",
                sale_price=10.0 + index, sale_allowed=True, track_inventory=False,
            )
            await product.update(sale_taxes=[["link", [tax.id]]])
            variant = await product.sole_variant()
            cls.vals.append({
                "order": {"id": cls.order.id},
                "product": {"id": product.id},
                "product_variant": {"id": variant.id},
                "quantity": 1,
                "description": f"Line {index}",
            })

    async def _per_line_loads(self, lines):
        """What each line's own effect reads — one line at a time, as effects run."""
        for line in lines:
            await line.fetch_related(
                "product_variant", "product_variant__product", "product_variant__product__uom",
                "product_variant__product__sale_taxes", "order", "order__pricelist",
            )

    async def _measure(self, build):
        Line = get_model("SaleOrderLine")
        await self._per_line_loads(await build(Line))  # warm caches, not part of the cost
        started = time.perf_counter()
        async with self.count_queries() as statements:
            lines = await build(Line)
            await self._per_line_loads(lines)
        return len(statements), (time.perf_counter() - started) * 1000

    async def test_one_at_a_time_against_together(self):
        async def one_at_a_time(Line):
            return [await Line.new(dict(v), False) for v in self.vals]

        async def together(Line):
            return await Line.new_many([dict(v) for v in self.vals], False)

        loop_queries, loop_ms = await self._measure(one_at_a_time)
        many_queries, many_ms = await self._measure(together)
        print(
            f"\nNEW_MANY COST ({self.LINES} lines): new() per line = {loop_queries} queries, "
            f"{loop_ms:.0f} ms;  new_many() = {many_queries} queries, {many_ms:.0f} ms"
        )
        # Measured at 40 against 1. Built together, every later load on the lines is one
        # query whatever their number; the docs (models/ui-effects.md) quote this figure.
        self.assertLessEqual(many_queries, 3, f"new_many issued {many_queries} queries")
        self.assertGreaterEqual(loop_queries, self.LINES, f"new() per line issued {loop_queries}")
