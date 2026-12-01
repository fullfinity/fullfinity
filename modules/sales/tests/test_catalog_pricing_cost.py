# SPDX-License-Identifier: Apache-2.0
"""What it costs to price one page of a quote's catalog.

The catalog prices the cards it shows by asking the line what it would charge: the line's
own effects, run over a page of unsaved lines in ONE request (the batched ui-effect). One
request is the network side. This measures the server side — how many statements that one
request issues for a page of 24, against a pricelist with rules and products with taxes —
because the batch runs each card through the single-line path, and a read that the single
line makes once becomes a read per card.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k catalog_pricing_cost
"""

import time
import uuid

from fullfinity.engine.Q import Q
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Request:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class TestCatalogPricingCost(TestCase):
    PAGE = 24
    RULES = 40

    @classmethod
    async def setUpClass(cls):
        unique = uuid.uuid4().hex[:6]
        Product = get_model("Product")
        Tax = get_model("Tax")

        cls.customer = await get_model("Contact").create(
            name=f"Catalog Cost Customer {unique}", entity_type="Company", is_customer=True
        )
        category = await get_model("ProductCategory").create(name=f"Catalog Cost {unique}")
        tax = await Tax.filter(Q(applies_on="Sale") | Q(applies_on="Both")).first()
        if not tax:
            tax = await Tax.create(name=f"Catalog Cost Tax {unique}", rate=15.0, applies_on="Both")

        cls.products = []
        for index in range(cls.PAGE):
            product = await Product.create(
                name=f"Catalog Cost P{index} {unique}",
                default_code=f"CC{index}{unique}",
                sale_price=100.0 + index,
                cost_price=50.0,
                category=category.id,
                sale_allowed=True,
                track_inventory=False,
            )
            await product.update(sale_taxes=[["link", [tax.id]]])
            cls.products.append(product)

        order = await get_model("SaleOrder").create(contact=cls.customer)
        await order.fetch_related("pricelist", "currency", "company")
        cls.order = order

        # A pricelist with real rules: a quantity break per product for some, a category
        # discount, and the rest on other products — what a trade pricelist looks like.
        PricelistItem = get_model("PricelistItem")
        for index in range(cls.RULES):
            product = cls.products[index % cls.PAGE]
            await PricelistItem.create(
                pricelist=order.pricelist.id,
                applied_on="Product",
                product=product.id,
                rule_type="Fixed Price",
                fixed_price=80.0 + index,
                min_quantity=10 + index,
            )
        await PricelistItem.create(
            pricelist=order.pricelist.id,
            applied_on="Product Category",
            category=category.id,
            rule_type="Discount",
            discount_pct=5.0,
        )

    async def _page_request(self):
        """Exactly what the catalog sends for a page: every card an unsaved line, the
        parent's own values attached."""
        from fullfinity.engine.api.api import perform_ui_effect

        order = self.order
        parent = {
            "id": order.id,
            "contact": {"id": self.customer.id},
            "pricelist": {"id": order.pricelist.id},
            "currency": {"id": order.currency.id} if order.currency else None,
            "company": {"id": order.company.id} if order.company else None,
        }
        return await perform_ui_effect(
            _Request(
                {
                    "init_mode": False,
                    "records": [
                        {
                            "field_name": "product",
                            "vals": {"product": {"id": p.id}, "quantity": 1, "order": parent},
                        }
                        for p in self.products
                    ],
                    "fields": ["product", "product_variant", "quantity", "unit_price", "taxes"],
                }
            ),
            "SaleOrderLine",
        )

    async def _measured_page(self):
        await self._page_request()  # warm: registry, caches — not what a reader pays per page
        started = time.perf_counter()
        async with self.count_queries() as statements:
            result = await self._page_request()
        elapsed = time.perf_counter() - started
        self.assertEqual(len(result["records"]), self.PAGE)
        repeated = {}
        for statement in statements:
            repeated[statement] = repeated.get(statement, 0) + 1
        worst = sorted(repeated.items(), key=lambda kv: kv[1], reverse=True)[:8]
        report = (
            f"{len(statements)} statements, {elapsed * 1000:.0f} ms for {self.PAGE} cards:\n  "
            + "\n  ".join(f"x{count}  {statement[:160]}" for statement, count in worst)
        )
        return statements, report

    async def test_the_pricelist_rules_are_read_once_per_page(self):
        """Not once per card: every card on the page belongs to the same order, so its
        pricelist's rules are one read. Per card, the cost grew with the PRICELIST — a
        trade list of a thousand rules read twenty-four times for one page."""
        statements, report = await self._measured_page()
        rule_reads = [s for s in statements if "FROM pricelistitem" in s or "FROM \"pricelistitem\"" in s]
        # Exactly one: zero would mean this test stopped seeing the read, not that it got free.
        self.assertEqual(len(rule_reads), 1, report)

    async def test_a_page_has_a_query_ceiling(self):
        """The page as a whole, on a FULL install — the shape a customer runs.

        Measured at 100 for 24 cards with every module installed (51 with sales alone, 120
        before the batch was built as one page). What remains per card is the line's own
        work for its product: resolving the variant, its attribute values and taxes, and the
        packaging inventory adds to the line's effect. The ceiling has headroom for a module
        adding a little more; what it must catch is a SHARED row going back to per-card.
        The sharp check for that is the rule-read test above."""
        statements, report = await self._measured_page()
        self.assertLessEqual(len(statements), 115, report)
