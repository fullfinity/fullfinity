# SPDX-License-Identifier: Apache-2.0
"""Product tags have a setup screen: typed onto a product, renamed/recoloured/deleted here.

Run with:
    ./fullfinity-server -c config.yaml test --module product -k product_tag_setup
"""

from fullfinity.engine.base import *
from fullfinity.engine.testing import TestCase


def _links(tree):
    if isinstance(tree, dict):
        if tree.get("type") == "settingsLink":
            yield tree.get("properties", {}).get("action")
        for value in tree.values():
            yield from _links(value)
    elif isinstance(tree, list):
        for item in tree:
            yield from _links(item)


class TestProductTagSetup(TestCase):
    async def test_setup_link_and_editable_list(self):
        UiView = get_model("UiView")
        WindowAction = get_model("WindowAction")
        tab = await UiView.filter(identifier="configuration_form_view_product").get()
        self.assertIn("product_tag_action", set(_links(tab.arch)))
        action = await WindowAction.filter(identifier="product_tag_action").get()
        await action.fetch_related("views")
        self.assertEqual([v.identifier for v in action.views], ["product_tag_list_view"])
        self.assertTrue(action.views[0].arch[0].get("editable"))

    async def test_admin_maintains_internal_user_reads(self):
        ProductTag = get_model("ProductTag")
        async with self.act_as_role("core_internal", "core_admin"):
            tag = await ProductTag.create(name="Probe Seasonal", color="#FDE388")
            await tag.update(color="#B9DFC7")
        async with self.act_as_role("core_internal"):
            self.assertIsNotNone(await ProductTag.filter(id=tag.id).first())
            with self.assertRaises(AccessError):
                await ProductTag.create(name="Not Allowed")

    async def test_deleting_a_tag_in_use_detaches_it(self):
        Product = get_model("Product")
        ProductTag = get_model("ProductTag")
        tag = await ProductTag.create(name="Probe Clearance")
        product = await Product.create(name="Probe Product", tags=[["link", [tag.id]]])
        await tag.delete()
        fresh = await Product.filter(id=product.id).get()
        await fresh.fetch_related("tags")
        self.assertEqual(list(fresh.tags), [])
