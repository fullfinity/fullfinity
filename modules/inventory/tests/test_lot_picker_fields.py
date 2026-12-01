# SPDX-License-Identifier: Apache-2.0
"""The transfer line's lot picker must ship the value its filter refers to.

`transfer_line_list_view` filters the Lot picker with `Q(product=product_variant__product)`
— "lots of this line's product". The client resolves that path against the serialized row,
and a reference it cannot resolve turns the whole filter into "match nothing": the picker
opens empty, with no error to explain it. So the composed view has to request the path.

The line list is normally reached EMBEDDED in the Transfer form, where the host's fetch list
is the one being built — so the path has to arrive there rooted at the relation that reaches
it (`lines__…`), and still be usable by the embedded view on its own. Unrooted, it reads as a
field on the host and fails that record's fetch outright.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.action_builder import process_views


class TestLotPickerFilterFields(TestCase):
    async def _process(self, identifier, model, view_type):
        UiView = get_model("UiView")
        view = await UiView.filter(identifier=identifier).first()
        self.assertIsNotNone(view, f"{identifier} must exist")
        return await process_views(view.arch, view_model=model, view_type=view_type)

    async def test_lot_filter_reference_is_requested(self):
        _arch, fields = await self._process("transfer_line_list_view", "TransferLine", "List")
        self.assertIn(
            "product_variant__product",
            fields,
            "the lot picker's filter names this path — without it the row carries no product "
            "for the client to substitute, and the picker silently lists nothing",
        )

    async def test_embedded_reference_is_rooted_at_the_host(self):
        arch, fields = await self._process("transfer_form_view", "Transfer", "Form")

        self.assertIn(
            "lines__product_variant__product",
            fields,
            "an embedded view's field reference must reach the host through its relation",
        )
        self.assertNotIn(
            "product_variant__product",
            fields,
            "unrooted, this reads as a field on Transfer and fails the whole record fetch",
        )

        # The embedded view keeps its own list relative to its own model, for when it is
        # opened standalone.
        embedded = self._embedded_line_view(arch)
        self.assertIsNotNone(embedded, "the transfer form embeds its line list")
        self.assertIn("product_variant__product", embedded["fields"])

    async def test_host_fetch_accepts_the_composed_field_list(self):
        """The end of the line: these fields go straight into the record query, where an
        unresolvable path raises instead of being ignored."""
        Transfer = get_model("Transfer")
        _arch, fields = await self._process("transfer_form_view", "Transfer", "Form")
        await Transfer.filter().with_fields(*fields).first()

    def _embedded_line_view(self, node):
        """Find the embedded TransferLine list view inside a processed Form arch."""
        if isinstance(node, dict):
            props = node.get("properties", {}) or {}
            if props.get("model") == "TransferLine":
                for view in props.get("views", []) or []:
                    if view.get("type") == "List":
                        return view
            for value in node.values():
                found = self._embedded_line_view(value)
                if found:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = self._embedded_line_view(item)
                if found:
                    return found
        return None
