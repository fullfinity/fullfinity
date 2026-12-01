# SPDX-License-Identifier: Apache-2.0
"""`apply_operations` — the one routine that applies a view's inheritance operations.

`resolve_inheritance` composes saved views with it, and the Builder's live preview of an
unsaved customization asks the server to compose with it too (the editor used to carry its
own JavaScript copy of the composer, which drifted). These pin the behaviours that copy
used to be tested for, now against the real thing.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.action_builder import apply_operations


class ApplyOperationsTests(TestCase):
    async def test_root_first_prepends_and_other_positions_append(self):
        arch = [{"type": "field", "name": "x"}]
        failures = apply_operations(arch, [
            {"action": "add", "target": {"root": True}, "position": "first", "value": {"type": "field", "name": "a"}},
            {"action": "add", "target": {"root": True}, "position": "inside", "value": {"type": "field", "name": "z"}},
        ])
        self.assertEqual(failures, [])
        self.assertEqual([n["name"] for n in arch], ["a", "x", "z"])

    async def test_a_link_button_is_addressed_by_its_field(self):
        arch = [{"type": "linkButton", "name": "cnt", "properties": {}}]
        apply_operations(arch, [
            {"action": "modify", "target": {"linkButton": "cnt"}, "value": {"properties": {"label": "Count"}}},
        ])
        self.assertEqual(arch[0]["properties"]["label"], "Count")

    async def test_remove_matches_a_dict_entry_on_the_keys_given(self):
        arch = [{"type": "field", "name": "x", "anchor": "x",
                 "properties": {"rowActions": [{"method": "a", "label": "A"}, {"method": "b"}]}}]
        apply_operations(arch, [
            {"action": "modify", "target": {"anchor": "x"},
             "value": {"properties": {"rowActions": [["remove", [{"method": "a"}]]]}}},
        ])
        self.assertEqual(arch[0]["properties"]["rowActions"], [{"method": "b"}])

    async def test_a_failing_operation_is_reported_and_the_rest_still_apply(self):
        arch = [{"type": "field", "name": "x"}]
        failures = apply_operations(arch, [
            {"action": "modify", "target": {"field": "missing"}, "value": {"properties": {"readonly": True}}},
            {"action": "modify", "target": {"field": "x"}, "value": {"properties": {"readonly": True}}},
        ])
        self.assertEqual([index for index, _error in failures], [0])
        self.assertTrue(arch[0]["properties"]["readonly"])


class MoveOperationTests(TestCase):
    """`move` relocates an existing node AS COMPOSED — with what other modules contributed to
    it — rather than a remove plus an add of a copy, which would freeze those contributions."""

    def _arch(self):
        return [
            {"type": "column", "anchor": "left", "content": [
                {"type": "field", "name": "a", "properties": {"groups": ["sales_user"]}},
                {"type": "field", "name": "b"},
            ]},
            {"type": "column", "anchor": "right", "content": [{"type": "field", "name": "c"}]},
        ]

    async def test_moves_the_node_with_its_contributions(self):
        arch = self._arch()
        failures = apply_operations(arch, [
            {"action": "move", "target": {"anchor": "left", "field": "a"},
             "destination": {"anchor": "right", "field": "c"}, "position": "after"},
        ])
        self.assertEqual(failures, [])
        self.assertEqual([n["name"] for n in arch[0]["content"]], ["b"])
        self.assertEqual([n["name"] for n in arch[1]["content"]], ["c", "a"])
        self.assertEqual(arch[1]["content"][1]["properties"]["groups"], ["sales_user"])

    async def test_a_later_contribution_still_reaches_the_moved_node(self):
        arch = self._arch()
        apply_operations(arch, [
            {"action": "move", "target": {"anchor": "left", "field": "a"},
             "destination": {"anchor": "right"}, "position": "inside"},
            {"action": "modify", "target": {"field": "a"},
             "value": {"properties": {"groups": [["add", ["sales_manager"]]]}}},
        ])
        self.assertEqual(arch[1]["content"][1]["properties"]["groups"], ["sales_user", "sales_manager"])

    async def test_moving_into_itself_fails_and_leaves_the_view_unchanged(self):
        arch = self._arch()
        failures = apply_operations(arch, [
            {"action": "move", "target": {"anchor": "left"}, "destination": {"anchor": "left", "field": "b"},
             "position": "after"},
        ])
        self.assertEqual([index for index, _e in failures], [0])
        self.assertEqual(arch, self._arch())

    async def test_the_validator_refuses_a_move_into_itself(self):
        from fullfinity.engine.view_inheritance_validation import validate_inheritance_ops

        findings = validate_inheritance_ops(self._arch(), [
            {"action": "move", "target": {"anchor": "left"}, "destination": {"anchor": "left", "field": "b"},
             "position": "after"},
        ], strict=True)
        self.assertTrue(any("into itself" in f for f in findings))
