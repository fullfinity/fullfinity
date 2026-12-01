# SPDX-License-Identifier: Apache-2.0
"""`modify` splices collection properties with command notation instead of assigning them.

A `modify` op assigns whatever it is given, so two modules contributing to the same collection
property (the common case being `groups` on a settings tab) silently drop one another — last
writer wins, no error, and the symptom is a role quietly losing access. Command notation
([["add", [...]]] to add, [["remove", [...]]] to remove) lets a module contribute its own entry
without restating — and without knowing — what anyone else put there.

Literal assignment stays the default for every property: a bare list means exactly what it
always did, so no existing view changes behaviour.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.action_builder import apply_operation, is_list_command, parse_target


def _tab(groups=None, **props):
    """A minimal arch carrying one anchored node, the shape these ops target in practice."""
    properties = dict(props)
    if groups is not None:
        properties["groups"] = list(groups)
    return [{"type": "tab", "name": "product", "anchor": "products", "properties": properties}]


def _modify(structure, value, anchor="products"):
    operation = {"action": "modify", "target": {"anchor": anchor}, "value": value}
    apply_operation(structure, "modify", parse_target(operation["target"]), operation)
    return structure


def _props(structure, anchor="products"):
    for node in structure:
        if node.get("anchor") == anchor:
            return node["properties"]
    raise AssertionError(f"no node with anchor {anchor}")


class ViewListCommandTests(TestCase):
    async def test_link_appends_without_dropping_existing(self):
        arch = _tab(groups=["core_admin"])
        _modify(arch, {"properties": {"groups": [["add", ["inventory_manager_group"]]]}})
        self.assertEqual(_props(arch)["groups"], ["core_admin", "inventory_manager_group"])

    async def test_two_contributors_both_survive(self):
        """The regression this exists for: with assignment, the second module wins outright."""
        arch = _tab(groups=["core_admin"])
        _modify(arch, {"properties": {"groups": [["add", ["inventory_manager_group"]]]}})
        _modify(arch, {"properties": {"groups": [["add", ["sales_manager_group"]]]}})
        self.assertEqual(
            _props(arch)["groups"],
            ["core_admin", "inventory_manager_group", "sales_manager_group"],
        )

    async def test_link_is_idempotent(self):
        arch = _tab(groups=["core_admin"])
        _modify(arch, {"properties": {"groups": [["add", ["core_admin", "sales_manager_group"]]]}})
        self.assertEqual(_props(arch)["groups"], ["core_admin", "sales_manager_group"])

    async def test_unlink_removes_scalar(self):
        arch = _tab(groups=["core_admin", "sales_manager_group"])
        _modify(arch, {"properties": {"groups": [["remove", ["sales_manager_group"]]]}})
        self.assertEqual(_props(arch)["groups"], ["core_admin"])

    async def test_unlink_matches_dict_entry_by_identifying_key(self):
        arch = _tab()
        _props(arch)["rowActions"] = [
            {"icon": "ExternalLink", "method": "action_view_credit", "tooltip": "View"},
            {"icon": "Trash", "method": "action_drop", "tooltip": "Drop"},
        ]
        _modify(arch, {"properties": {"rowActions": [["remove", [{"method": "action_drop"}]]]}})
        self.assertEqual([a["method"] for a in _props(arch)["rowActions"]], ["action_view_credit"])

    async def test_commands_run_in_written_order(self):
        arch = _tab(groups=["core_admin"])
        _modify(
            arch,
            {"properties": {"groups": [["add", ["temp_group"]], ["remove", ["core_admin"]]]}},
        )
        self.assertEqual(_props(arch)["groups"], ["temp_group"])

    async def test_absent_property_is_created(self):
        arch = _tab()
        _modify(arch, {"properties": {"groups": [["add", ["core_admin"]]]}})
        self.assertEqual(_props(arch)["groups"], ["core_admin"])

    async def test_node_level_property_also_splices(self):
        """The Dashboard grid reads `groups` off the node rather than `properties`."""
        arch = [{"type": "widget", "anchor": "tile", "groups": ["core_admin"]}]
        _modify(arch, {"groups": [["add", ["sales_manager_group"]]]}, anchor="tile")
        self.assertEqual(arch[0]["groups"], ["core_admin", "sales_manager_group"])

    # ------------------------------------------------------------------ literals unchanged

    async def test_bare_list_still_assigns(self):
        """Backwards compatibility: every view in the tree relies on this."""
        arch = _tab(groups=["core_admin", "inventory_manager_group"])
        _modify(arch, {"properties": {"groups": ["invoicing_admin"]}})
        self.assertEqual(_props(arch)["groups"], ["invoicing_admin"])

    async def test_list_of_dicts_stays_literal(self):
        arch = _tab()
        _props(arch)["totals"] = [{"name": "subtotal"}]
        _modify(arch, {"properties": {"totals": [{"name": "tax"}]}})
        self.assertEqual(_props(arch)["totals"], [{"name": "tax"}])

    async def test_pair_list_with_unknown_verb_stays_literal(self):
        """Only L/U mark a command batch, so a literal list of pairs is never reinterpreted."""
        arch = _tab()
        _props(arch)["choices"] = [["a", "b"]]
        self.assertFalse(is_list_command([["a", "b"]]))
        _modify(arch, {"properties": {"choices": [["c", "d"]]}})
        self.assertEqual(_props(arch)["choices"], [["c", "d"]])

    async def test_partial_command_shape_stays_literal(self):
        self.assertFalse(is_list_command([["add", ["x"]], "not_a_command"]))
        self.assertFalse(is_list_command([]))
        self.assertFalse(is_list_command("core_admin"))

    async def test_other_keys_still_assign_alongside_a_command(self):
        arch = _tab(groups=["core_admin"], icon="Package")
        _modify(
            arch,
            {"title": "Catalog", "properties": {"icon": "Boxes", "groups": [["add", ["x"]]]}},
        )
        node = arch[0]
        self.assertEqual(node["title"], "Catalog")
        self.assertEqual(_props(arch)["icon"], "Boxes")
        self.assertEqual(_props(arch)["groups"], ["core_admin", "x"])

    # ------------------------------------------------------------------ rejected shapes

    async def test_structural_property_rejects_commands(self):
        """`content` composes with add/remove/replace — a second spelling would be ambiguity."""
        arch = [{"type": "column", "anchor": "col", "content": [{"type": "field", "name": "a"}]}]
        with self.assertRaises(ValueError):
            _modify(arch, {"content": [["add", [{"type": "field", "name": "b"}]]]}, anchor="col")

    async def test_non_list_payload_rejected(self):
        arch = _tab(groups=["core_admin"])
        with self.assertRaises(ValueError):
            _modify(arch, {"properties": {"groups": [["add", "sales_manager_group"]]}})


class ModifyIntoAbsentPropertiesTests(TestCase):
    """A node with no `properties` at all (common in YAML: `- type: field / name: x`) used to
    have a modify's whole `properties` dict ASSIGNED, so a command inside it was stored verbatim
    — `groups: [["add", ["g"]]]` — which the group gates then read as a group nobody holds (and
    the link-button gate crashed on, a list being unhashable). It must merge into `{}`."""

    async def test_command_splices_into_absent_properties(self):
        arch = [{"type": "field", "name": "x", "anchor": "x_node"}]
        _modify(arch, {"properties": {"groups": [["add", ["sales_manager_group"]]]}}, anchor="x_node")
        self.assertEqual(arch[0]["properties"]["groups"], ["sales_manager_group"])

    async def test_plain_value_into_absent_properties(self):
        arch = [{"type": "field", "name": "x", "anchor": "x_node"}]
        _modify(arch, {"properties": {"readonly": True}}, anchor="x_node")
        self.assertEqual(arch[0]["properties"], {"readonly": True})
