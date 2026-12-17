# SPDX-License-Identifier: Apache-2.0
"""A packaging's Variant field follows the company's variants setting, not only the product.

The product grid gated the column on the product's own "Has Variants" flag, which can be set
while the company has variants switched off (seeded or imported that way) — so a company
that does not use variants saw a Variant picker on every such product's packaging.
"""

import copy

from fullfinity.engine.action_builder import apply_view_gating
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

VIEWS = (
    "product_packaging_inline_list_view",
    "product_packaging_form_view",
    "product_packaging_list_view",
)


def _variant_nodes(node):
    if isinstance(node, list):
        for item in node:
            yield from _variant_nodes(item)
    elif isinstance(node, dict):
        if node.get("type") == "field" and node.get("name") == "product_variant":
            yield node
        for value in node.values():
            if isinstance(value, (list, dict)):
                yield from _variant_nodes(value)


class TestPackagingVariantFollowsSetting(TestCase):
    async def _set_variants(self, on):
        # Written straight to storage: this is about the views, and the demo's variant
        # products would (rightly) refuse switching the setting off through the form.
        Params = get_model("Params")
        param, _ = await Params.get_or_create(name="product_use_variants", defaults={"value": "false"})
        await param.update(value="true" if on else "false")

    async def _gated(self, identifier):
        view = await get_model("UiView").filter(identifier=identifier).first()
        arch = copy.deepcopy(view.arch)
        await apply_view_gating(arch, "ProductPackaging")
        nodes = list(_variant_nodes(arch))
        self.assertTrue(nodes, f"{identifier} no longer shows product_variant")
        return nodes

    async def test_hidden_with_variants_off(self):
        await self._set_variants(False)
        for identifier in VIEWS:
            for node in await self._gated(identifier):
                self.assertIs(node["properties"]["visible"], False, identifier)

    async def test_shown_with_variants_on(self):
        await self._set_variants(True)
        for identifier in VIEWS:
            for node in await self._gated(identifier):
                self.assertIsNot(node.get("properties", {}).get("visible"), False, identifier)
