# SPDX-License-Identifier: Apache-2.0
"""A model's main form shows its custom fields in one automatic Custom Fields tab.

A field defined at runtime (a `CustomField`) that no view places is a column nobody sees, so
`processed_view_arch` adds the tab to the model's own form (`inject_custom_fields_tab`).
It is computed, never stored: these pin that it appears once however many fields there are,
leaves out what it should, and lands in a declared `custom_fields` tab when a view has one.
"""
from fullfinity.engine.action_builder import (
    CUSTOM_FIELDS_ANCHOR, inject_custom_fields_tab, model_own_view, processed_view_arch,
    resolve_inheritance,
)
from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_prop_schema import validate_node_types


def _tabs_anchored(arch, anchor):
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "tab" and node.get("anchor") == anchor:
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(arch)
    return found


def _field_names(node):
    names = []

    def walk(n):
        if isinstance(n, dict):
            if n.get("type") == "field" and n.get("name"):
                names.append(n["name"])
            for value in n.values():
                walk(value)
        elif isinstance(n, list):
            for item in n:
                walk(item)

    walk(node)
    return names


async def _contact_field(label, field_type="Char", **extra):
    reg = await get_model("ModelRegistry").filter(model="Contact").first()
    return (await get_model("CustomField").create(
        label=label, field_type=field_type, target_model=reg.id, **extra
    ))[0]


async def _main_form(model="Contact"):
    view = await model_own_view(model, "Form")
    resolved = await resolve_inheritance(view)
    arch, fields = await processed_view_arch(view, resolved, model, "Form")
    return arch, fields


class CustomFieldsTabTest(TestCase):
    async def test_no_custom_fields_no_tab(self):
        arch, _ = await _main_form("Company")
        self.assertEqual(_tabs_anchored(arch, CUSTOM_FIELDS_ANCHOR), [])

    async def test_fields_added_at_different_times_share_one_tab(self):
        first = await _contact_field("Delivery Window")
        arch, fields = await _main_form()
        tabs = _tabs_anchored(arch, CUSTOM_FIELDS_ANCHOR)
        self.assertEqual(len(tabs), 1)
        self.assertEqual(_field_names(tabs[0]), [first.name])
        self.assertIn(first.name, fields, "the tab's field must be fetched with the record")

        second = await _contact_field("Loyalty Tier")
        arch, _ = await _main_form()
        tabs = _tabs_anchored(arch, CUSTOM_FIELDS_ANCHOR)
        self.assertEqual(len(tabs), 1)
        self.assertEqual(_field_names(tabs[0]), [first.name, second.name])

    async def test_deprecated_archived_and_binary_fields_are_left_out(self):
        kept = await _contact_field("Kept")
        retired = await _contact_field("Retired")
        await retired.action_deprecate()
        archived = await _contact_field("Switched Off")
        await archived.update(active=False)
        raw = await _contact_field("Raw Bytes", field_type="Binary")
        arch, _ = await _main_form()
        names = _field_names(_tabs_anchored(arch, CUSTOM_FIELDS_ANCHOR)[0])
        self.assertIn(kept.name, names)
        for absent in (retired, archived, raw):
            self.assertNotIn(absent.name, names)

    async def test_only_the_models_own_form(self):
        await _contact_field("Only On Main")
        UiView = get_model("UiView")
        own = await model_own_view("Contact", "Form")
        other = await UiView.filter(
            model="Contact", type="Form", inherited_view__isnull=True, id__neq=own.id
        ).first()
        if other is None:
            self.skipTest("Contact has a single form")
        resolved = await resolve_inheritance(other)
        arch, _ = await processed_view_arch(other, resolved, "Contact", "Form")
        self.assertEqual(_tabs_anchored(arch, CUSTOM_FIELDS_ANCHOR), [])

    async def test_layout_pairs_narrow_fields_and_widens_lists_and_text(self):
        a = await _contact_field("Alpha")
        b = await _contact_field("Beta", field_type="Integer")
        notes = await _contact_field("Long Notes", field_type="Text")
        arch, _ = await _main_form()
        rows = _tabs_anchored(arch, CUSTOM_FIELDS_ANCHOR)[0]["content"]
        self.assertEqual([c["span"] for c in rows[0]["content"]], [6, 6])
        self.assertEqual(_field_names(rows[0]), [a.name, b.name])
        self.assertEqual([c["span"] for c in rows[-1]["content"]], [12])
        self.assertEqual(_field_names(rows[-1]), [notes.name])

    async def test_placed_field_is_not_repeated_and_declared_tab_is_used(self):
        placed = await _contact_field("Placed")
        loose = await _contact_field("Loose")
        arch = [
            {"type": "field", "name": placed.name},
            {"type": "tabs", "content": [
                {"type": "tab", "title": "Custom Fields", "anchor": CUSTOM_FIELDS_ANCHOR, "content": []},
            ]},
        ]
        inject_custom_fields_tab("Contact", arch)
        tabs = _tabs_anchored(arch, CUSTOM_FIELDS_ANCHOR)
        self.assertEqual(len(tabs), 1)
        self.assertEqual(_field_names(tabs[0]), [loose.name])

    async def test_a_form_without_tabs_gets_a_tab_strip(self):
        field = await _contact_field("Strip")
        arch = [{"type": "row", "content": []}]
        inject_custom_fields_tab("Contact", arch)
        self.assertEqual(arch[-1]["type"], "tabs")
        self.assertEqual(_field_names(arch[-1]), [field.name])


class CustomFieldsTitleReservedTest(TestCase):
    async def test_custom_fields_title_needs_the_reserved_anchor(self):
        bad = [{"type": "tabs", "content": [{"type": "tab", "title": "Custom Fields", "anchor": "extras", "content": []}]}]
        with self.assertRaises(UserError):
            validate_node_types(bad, "probe", "Form")
        good = [{"type": "tabs", "content": [{"type": "tab", "title": "Custom Fields", "anchor": CUSTOM_FIELDS_ANCHOR, "content": []}]}]
        validate_node_types(good, "probe", "Form")
