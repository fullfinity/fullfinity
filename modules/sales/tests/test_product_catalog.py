# SPDX-License-Identifier: Apache-2.0
"""What a quote's product catalog relies on from the server.

The catalog draws a price on every card WITHOUT a second pricing path: it asks the line what
it would charge, by running the line's own effect over unsaved lines in one batched request.
So the price on a card is the price the line gets — and a product with options answers with
the configurator instead of a price, which is how the card knows to ask rather than count.

Also the save-time half of the `catalog:` declaration rule (the build-time half and the rule
itself are pinned in core's test_list_catalog_gate).

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k product_catalog
"""

import uuid

from fullfinity.engine.base import *
from fullfinity.engine.testing import TestCase


class _Request:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class ProductCatalogPricingTest(TestCase):
    async def setUp(self):
        await super().setUp()
        unique = uuid.uuid4().hex[:6]
        Product = get_model("Product")
        self.customer = await get_model("Contact").create(
            name=f"Catalog Customer {unique}", is_customer=True
        )
        self.plain = await Product.create(
            name=f"Catalog Plain {unique}", default_code=f"CP{unique}",
            sale_price=42.0, track_inventory=False, sale_allowed=True,
        )

        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        colour = await ProductAttribute.create(name=f"Catalog Colour {unique}", default_create_variant="Always")
        red = await ProductAttributeValue.create(attribute=colour, name="Red")
        blue = await ProductAttributeValue.create(attribute=colour, name="Blue")
        configurable = await Product.create(
            name=f"Catalog Tee {unique}", default_code=f"CT{unique}",
            sale_price=20.0, track_inventory=False, sale_allowed=True, has_variants=True,
        )
        await get_model("ProductTemplateAttributeLine").create(
            product=configurable, attribute=colour, value_ids=[["link", red.id], ["link", blue.id]],
        )
        self.configurable = await Product.filter(id=configurable.id).first()
        self.order = await get_model("SaleOrder").create(contact=self.customer)

    async def _cards(self, products):
        """Exactly the request the catalog sends for a page of cards."""
        from fullfinity.engine.api.api import perform_ui_effect

        order = self.order
        await order.fetch_related("pricelist", "currency", "company")
        parent = {
            "id": order.id,
            "contact": {"id": self.customer.id},
            "pricelist": {"id": order.pricelist.id} if order.pricelist else None,
            "currency": {"id": order.currency.id} if order.currency else None,
            "company": {"id": order.company.id} if order.company else None,
        }
        result = await perform_ui_effect(
            _Request(
                {
                    "init_mode": False,
                    "records": [
                        {
                            "field_name": "product",
                            "vals": {"product": {"id": p.id}, "quantity": 1, "order": parent},
                        }
                        for p in products
                    ],
                    "fields": ["product", "product_variant", "quantity", "unit_price"],
                }
            ),
            "SaleOrderLine",
        )
        return result["records"]

    async def test_a_card_is_priced_as_its_line_would_be(self):
        [card] = await self._cards([self.plain])
        variant = await self.plain.sole_variant()
        await self.order.fetch_related("pricelist")
        expected = await self.order.pricelist.get_product_price(variant, 1.0, contact=self.customer)
        self.assertAlmostEqual(card.get("unit_price"), expected, places=2)
        self.assertNotIn("_action", card)

    async def test_a_quantity_break_reprices_the_line_the_card_shows(self):
        """A card already on the document shows its LINE's price, which the stepper changes
        through the line's own quantity effect — so a pricelist's minimum-quantity break must
        land on the line when the catalog steps it past the threshold."""
        from fullfinity.engine.api.api import perform_ui_effect

        await self.order.fetch_related("pricelist")
        await get_model("PricelistItem").create(
            pricelist=self.order.pricelist.id,
            applied_on="Product",
            product=self.plain.id,
            rule_type="Fixed Price",
            fixed_price=30.0,
            min_quantity=10,
        )
        variant = await self.plain.sole_variant()
        [card] = await self._cards([self.plain])
        self.assertAlmostEqual(card.get("unit_price"), 42.0, places=2)

        stepped = await perform_ui_effect(
            _Request(
                {
                    "init_mode": False,
                    "field_name": "quantity",
                    "vals": {
                        "product": {"id": self.plain.id},
                        "product_variant": {"id": variant.id},
                        "quantity": 10,
                        "unit_price": 42.0,
                        "order": {
                            "id": self.order.id,
                            "contact": {"id": self.customer.id},
                            "pricelist": {"id": self.order.pricelist.id},
                        },
                    },
                    "fields": ["product", "product_variant", "quantity", "unit_price"],
                }
            ),
            "SaleOrderLine",
        )
        self.assertAlmostEqual(stepped.get("unit_price"), 30.0, places=2)

    async def test_a_product_with_options_asks_instead_of_pricing(self):
        [card] = await self._cards([self.configurable])
        action = card.get("_action")
        self.assertIsNotNone(action, "a product in several forms must ask which one")
        self.assertEqual(action.get("model"), "ProductConfigurator")

    async def test_a_page_is_one_answer_per_card_in_order(self):
        cards = await self._cards([self.configurable, self.plain])
        self.assertEqual(len(cards), 2)
        self.assertIn("_action", cards[0])
        self.assertNotIn("_action", cards[1])


class CatalogDeclarationSaveTest(TestCase):
    """A third-party module never runs the build gate — the rule must hold at save too."""

    async def _make(self, view):
        return await get_model("UiView").create(
            name="probe_catalog_list",
            identifier="probe_catalog_list",
            type="List",
            model="SaleOrderLine",
            arch=[
                {
                    "catalog": {
                        "item": "product",
                        "quantity": "quantity",
                        "view": view,
                    },
                    "content": [
                        {"type": "field", "name": "product"},
                        {"type": "field", "name": "quantity"},
                        {"type": "field", "name": "unit_price"},
                    ],
                }
            ],
        )

    async def test_a_catalog_naming_a_missing_view_is_refused(self):
        with self.assertRaises(UserError) as caught:
            await self._make("product_catalog_kanban_vew")
        self.assertIn("not a view", str(caught.exception))

    async def test_a_resolving_catalog_saves(self):
        self.assertIsNotNone(await self._make("product_catalog_kanban_view"))

    async def test_extending_a_card_with_a_line_field_the_line_lacks_is_refused(self):
        """The CARD's side: a module extending the product card after sales is installed is
        checked against the sales line then — the catalog's own check has already run."""
        UiView = get_model("UiView")
        card = await UiView.filter(identifier="product_catalog_kanban_view").first()

        async def extend(identifier, field_name):
            return await UiView.create(
                name=identifier, identifier=identifier, type="Kanban", model="Product",
                inherited_view=card.id,
                arch={"operations": [{
                    "action": "add",
                    "target": {"anchor": "catalog_card_identity", "field": "default_code"},
                    "position": "after",
                    "value": {"type": "field", "name": field_name,
                              "properties": {"source": "line", "widget": "Text"}},
                }]},
            )

        with self.assertRaises(UserError) as caught:
            await extend("probe_card_typo", "unit_prce")
        self.assertIn("unit_prce", str(caught.exception))
        self.assertIsNotNone(await extend("probe_card_ok", "quantity"))
