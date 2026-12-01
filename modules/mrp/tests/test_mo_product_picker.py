# SPDX-License-Identifier: Apache-2.0
"""The manufacturing order's Product picker offers only what can be manufactured: a product
with an active bill that is not a kit. Pins the server half of the picker — the composed
form still carries the filter, and the picker's search applies it."""

import os

import fullfinity
from fullfinity.engine.base import get_model
from fullfinity.engine.q_expression_utils import eval_client_q
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import compose_forms_for_models

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))


def _nodes(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from _nodes(item)


class TestManufacturingOrderProductPicker(TestCase):
    async def _picker_filter(self):
        forms = compose_forms_for_models(REPO_ROOT, ["ManufacturingOrder"])
        arch = forms["ManufacturingOrder"]["manufacturing_order_form_view"]
        nodes = [n for n in _nodes(arch) if n.get("type") == "field" and n.get("name") == "product_variant"]
        filters = [(n.get("properties") or {}).get("filter") for n in nodes]
        self.assertTrue(any(filters), "the order form's Product picker lost its filter")
        return next(f for f in filters if f)

    async def test_picker_offers_only_manufacturable_products(self):
        Product = get_model("Product")
        Variant = get_model("ProductVariant")
        built = await Product.create(name="Picker Built Thing", track_inventory=True)
        bare = await Product.create(name="Picker Bare Thing", track_inventory=True)
        await get_model("Bom").create(product=built.id, quantity=1.0)

        filters = eval_client_q(await self._picker_filter(), {"term": "Picker"})
        offered = await Variant.name_search(term="Picker", limit=20, filters=filters)
        names = {v.product_id for v in offered}

        self.assertIn(built.id, names)
        self.assertNotIn(bare.id, names, "a product with no bill of materials was offered")
