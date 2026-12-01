# SPDX-License-Identifier: Apache-2.0
"""A one-to-many on a form that names no widget is still an embedded List — composition must
load its list view, so the rows' relational cells come back with their names.

The product's Attributes grid says only `name: attribute_lines` (its `widget: List` was the
type's default, so it was removed as redundant). Composition used to decide whether to load an
embedded list's own view from the LITERAL widget, so after that the attribute lines were fetched
with no columns resolved and the Attribute and Values cells went blank after a save.
"""

from fullfinity.engine.action_builder import process_views, resolve_inheritance
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestEmbeddedListDefaultWidget(TestCase):
    async def test_product_attribute_lines_compose_their_list_view(self):
        view = await get_model("UiView").filter(identifier="product_form_view").get()
        resolved = await resolve_inheritance(view)
        _arch, fields = await process_views(resolved.arch, view_model="Product", view_type="Form")

        self.assertIn(
            "attribute_lines__attribute",
            fields,
            "the Attributes grid was composed without its list view, so its Attribute column "
            "is never fetched",
        )
        self.assertIn("attribute_lines__value_ids", fields)
