# SPDX-License-Identifier: Apache-2.0
"""A Search view may only filter, group or facet on a STORED field.

A `store=False` field — a `related_field` passthrough, or a `calculate` that never asked to
be stored — has no database column. The view itself loads fine and the list opens fine; the
field is offered in Filter By / Organize By like any other, and Postgres only raises
`UndefinedColumnError` at the moment a user picks it.

Nothing caught that before: the auto-generation paths in `action_builder` skip non-stored
fields when they DERIVE a list's columns and groupings, but an *authored* `group`/`filter`
node was taken at face value all the way to SQL. `UiView._validate_view` now rejects it.

The update path matters as much as create: a view is authored once and then edited, and a
module upgrade re-imports an existing view through `update()`. Guarding only creation would
mean the very first `-u` after an edit ships the broken view.

Guards the checks in modules/core/models/ui_view.py.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.testing import TestCase


class SearchViewStoredFieldTest(TestCase):
    """`Contact.display_name` is computed and not stored — a faithful stand-in for the
    real cases (an ECO's `product` coming from `bom__product`, a variant's `category`
    from `product__category`)."""

    async def _make(self, identifier, arch):
        UiView = get_model("UiView")
        return await UiView.create(
            name=identifier, identifier=identifier, type="Search", model="Contact", arch=arch,
        )

    STORED_GROUP = [{"type": "group", "identifier": "g_ok", "name": "name", "description": "Name"}]

    async def test_a_stored_field_is_accepted(self):
        view = await self._make("probe_search_stored", self.STORED_GROUP)
        self.assertIsNotNone(view)

    async def test_grouping_on_a_non_stored_field_is_rejected(self):
        with self.assertRaises(UserError):
            await self._make("probe_search_group_unstored", [
                {"type": "group", "identifier": "g_bad", "name": "display_name",
                 "description": "Display Name"},
            ])

    async def test_filtering_on_a_non_stored_field_is_rejected(self):
        with self.assertRaises(UserError):
            await self._make("probe_search_filter_unstored", [
                {"type": "filter", "identifier": "f_bad", "description": "Named",
                 "filter": "(Q(display_name='x'))"},
            ])

    async def test_browse_panel_on_a_non_stored_field_is_rejected(self):
        with self.assertRaises(UserError):
            await self._make("probe_search_panel_unstored", [
                {"type": "browsepanel", "name": "display_name", "description": "Display Name"},
            ])

    async def test_the_same_rule_applies_on_UPDATE_not_only_create(self):
        """The half that actually bites: views are edited after they are authored, and a
        module upgrade re-imports every existing view through `update()`. A create-only
        guard would pass the edit straight through to the next `-u`."""
        view = await self._make("probe_search_update", self.STORED_GROUP)
        with self.assertRaises(UserError):
            await view.update(arch=[
                {"type": "group", "identifier": "g_bad", "name": "display_name",
                 "description": "Display Name"},
            ])

    async def test_a_form_rule_may_still_reference_a_non_stored_field(self):
        """The restriction is about SQL, not about the field being unusable. A form's
        `visible`/`readonly` rule is resolved client-side against the loaded record, where
        a computed field is present and perfectly valid — so it must NOT be rejected."""
        UiView = get_model("UiView")
        view = await UiView.create(
            name="probe_form_unstored", identifier="probe_form_unstored", type="Form",
            model="Contact",
            arch=[{
                "type": "row",
                "content": [{
                    "type": "column", "span": 6,
                    "content": [
                        {"type": "field", "name": "display_name", "properties": {"widget": "TextInput"}},
                        {"type": "field", "name": "name",
                         "properties": {"widget": "TextInput", "visible": "Q(display_name__isnull=False)"}},
                    ],
                }],
            }],
        )
        self.assertIsNotNone(view)
