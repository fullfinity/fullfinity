# SPDX-License-Identifier: Apache-2.0
"""The shop category form edits what it shows.

`image`/`og_image` were drawn with `Image` and `meta_title`/`meta_keywords` with `Text` —
both display-only widgets, so none of them could be changed from the form — and the
Products field used a widget with no list view, which rendered no rows.
"""

import os

import yaml

from fullfinity.engine.testing import TestCase

_DISPLAY_ONLY = {"Image", "Text", "Badge"}


def _fields(nodes):
    for node in nodes or []:
        if isinstance(node, dict):
            if node.get("type") == "field":
                yield node
            yield from _fields(node.get("content"))


class TestCategoryFormEditable(TestCase):
    def _form(self):
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "views", "ecommerce_category_views.yaml"
        )
        with open(path) as fh:
            records = yaml.safe_load(fh)
        return next(r for r in records if r.get("identifier") == "ecommerce_category_form_view")

    def test_every_form_field_is_editable(self):
        for node in _fields(self._form()["arch"]):
            widget = (node.get("properties") or {}).get("widget")
            self.assertNotIn(widget, _DISPLAY_ONLY, f"{node['name']} is drawn display-only")

    def test_products_embed_a_list_view(self):
        products = next(n for n in _fields(self._form()["arch"]) if n["name"] == "products")
        self.assertEqual(products["properties"].get("widget"), "List")
        self.assertTrue(products["properties"].get("view"))
