# SPDX-License-Identifier: Apache-2.0
"""The transfer line's lot picker scopes by the row's own variant, and an embedded view's
field references reach the host through its relation.

The lot picker filters with `Q(product__variants=product_variant)` — on the searched side,
reading only the row's own variant. A filter reaching THROUGH the row (`product_variant__product`)
silently stopped filtering on a new or changed row, which holds a just-picked variant as its
id and name only.

The line list is normally reached EMBEDDED in the Transfer form, where the host's fetch list
is the one being built — so a path the list reads through a relation has to arrive there
rooted at the relation that reaches it (`lines__…`), and still be usable by the embedded view
on its own. Unrooted, it reads as a field on the host and fails that record's fetch outright.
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

    async def test_lot_picker_scopes_by_the_row_s_own_variant(self):
        """The lot picker's filter reads the row's OWN variant, on the searched side
        (`Q(product__variants=product_variant)`), not a path through it: a new or changed
        row holds a just-picked variant as its id and name only, so a filter reaching
        through it to the product silently stopped filtering."""
        arch, fields = await self._process("transfer_line_list_view", "TransferLine", "List")
        lot = self._field_node(arch, "lot")
        self.assertIsNotNone(lot, "the line list has a lot picker")
        picker_filter = (lot.get("properties") or {}).get("filter") or ""
        self.assertIn("product_variant", picker_filter)
        self.assertNotIn("product_variant__", picker_filter)
        self.assertIn("product_variant", fields)

    async def test_embedded_reference_is_rooted_at_the_host(self):
        arch, fields = await self._process("transfer_form_view", "Transfer", "Form")

        # The line list reads its unit's precision through a relation (`uom__rounding`);
        # embedded in the transfer form it must be fetched through the host's relation.
        self.assertIn(
            "lines__uom__rounding",
            fields,
            "an embedded view's field reference must reach the host through its relation",
        )
        self.assertNotIn(
            "uom__rounding",
            fields,
            "unrooted, this reads as a field on Transfer and fails the whole record fetch",
        )

        # The embedded view keeps its own list relative to its own model, for when it is
        # opened standalone.
        embedded = self._embedded_line_view(arch)
        self.assertIsNotNone(embedded, "the transfer form embeds its line list")
        self.assertIn("uom__rounding", embedded["fields"])

    async def test_host_fetch_accepts_the_composed_field_list(self):
        """The end of the line: these fields go straight into the record query, where an
        unresolvable path raises instead of being ignored."""
        Transfer = get_model("Transfer")
        _arch, fields = await self._process("transfer_form_view", "Transfer", "Form")
        await Transfer.filter().with_fields(*fields).first()

    def _field_node(self, node, name):
        """The first `field` node bound to `name` in a processed arch."""
        if isinstance(node, dict):
            if node.get("type") == "field" and node.get("name") == name:
                return node
            for value in node.values():
                found = self._field_node(value, name)
                if found:
                    return found
        elif isinstance(node, list):
            for item in node:
                found = self._field_node(item, name)
                if found:
                    return found
        return None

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
