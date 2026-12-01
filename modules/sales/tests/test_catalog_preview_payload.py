# SPDX-License-Identifier: Apache-2.0
"""The catalog's preview request, exactly as the browser sends it.

A page of cards is previewed in ONE batched ui-effect request: every card an unsaved line
carrying the line's own defaults and the WHOLE order form as its parent. The cost tests drive
a trimmed payload; this one drives the real shape — defaults from the line's init effect,
the parent as the form posts it, plain and configurable products mixed — because the batch
builds every entry as one set, and a payload shape the trimmed tests never sent is where
that can go wrong.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k catalog_preview_payload
"""

import uuid

from fullfinity.engine.base import *
from fullfinity.engine.testing import TestCase


class _Request:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class CatalogPreviewPayloadTest(TestCase):
    async def setUp(self):
        await super().setUp()
        unique = uuid.uuid4().hex[:6]
        Product = get_model("Product")
        self.customer = await get_model("Contact").create(name=f"Preview Customer {unique}", is_customer=True)
        self.plain = [
            await Product.create(
                name=f"Preview Plain {i} {unique}", default_code=f"PP{i}{unique}",
                sale_price=10.0 + i, sale_allowed=True, track_inventory=False,
            )
            for i in range(3)
        ]
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        colour = await ProductAttribute.create(name=f"Preview Colour {unique}", default_create_variant="Always")
        red = await ProductAttributeValue.create(attribute=colour, name="Red")
        blue = await ProductAttributeValue.create(attribute=colour, name="Blue")
        configurable = await Product.create(
            name=f"Preview Tee {unique}", default_code=f"PT{unique}",
            sale_price=20.0, sale_allowed=True, track_inventory=False, has_variants=True,
        )
        await get_model("ProductTemplateAttributeLine").create(
            product=configurable, attribute=colour, value_ids=[["link", red.id], ["link", blue.id]],
        )
        self.configurable = await Product.filter(id=configurable.id).first()
        self.order = await get_model("SaleOrder").create(contact=self.customer)

    async def _form_values(self):
        """The order as its form posts it (see test_form_effect_cost)."""
        from fullfinity.engine.action_builder import process_views
        from fullfinity.engine.api.api import build_record_payload
        from fullfinity.engine.reports import convert_to_serializable, to_dict

        view = await get_model("UiView").filter(model="SaleOrder", type="Form").order_by("priority ASC", "id ASC").first()
        _arch, fields = await process_views(view.arch, view_model="SaleOrder", view_type="Form")
        payload = await build_record_payload("SaleOrder", self.order.id, list(fields))
        values = convert_to_serializable(to_dict(payload))
        values.pop("_updatable", None)
        values["id"] = self.order.id
        values.pop("lines", None)  # the grid's own rows are never part of its parent
        return values

    async def test_a_mixed_page_previews_in_one_batch(self):
        from fullfinity.engine.api.api import perform_ui_effect

        parent = await self._form_values()
        defaults = await perform_ui_effect(
            _Request({"init_mode": True, "vals": {"order": parent}}), "SaleOrderLine"
        )
        products = self.plain + [self.configurable]
        result = await perform_ui_effect(
            _Request({
                "init_mode": False,
                "records": [
                    {"field_name": "product",
                     "vals": {**defaults, "product": {"id": p.id, "display_name": p.name}, "order": parent}}
                    for p in products
                ],
            }),
            "SaleOrderLine",
        )
        cards = result["records"]
        self.assertEqual(len(cards), len(products))
        for card, product in zip(cards[:3], self.plain):
            self.assertAlmostEqual(card.get("unit_price"), product.sale_price, places=2)
            self.assertNotIn("_action", card)
        self.assertIn("_action", cards[3])
