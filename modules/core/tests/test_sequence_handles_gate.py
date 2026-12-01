# SPDX-License-Identifier: Apache-2.0
"""A `sequence` field is drawn as drag handles, never typed as a number.

Swept by hand once (every form and list) and back in seven lists within months, so the views
gate holds it now. Pins what it refuses and what it deliberately lets through: a list whose
root declares `reorderable` or is editable already draws handles in place of the column.
"""
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import check_sequence_handles


def _list(root_extra=None, sequence_props=None):
    seq = {"type": "field", "name": "sequence"}
    if sequence_props:
        seq["properties"] = sequence_props
    root = {"content": [seq, {"type": "field", "name": "name"}]}
    root.update(root_extra or {})
    return [root]


class TestSequenceHandlesGate(TestCase):
    async def test_a_plain_list_showing_sequence_fails(self):
        self.assertEqual(len(check_sequence_handles(_list(), "List")), 1)

    async def test_a_reorderable_list_passes(self):
        self.assertEqual(check_sequence_handles(_list({"reorderable": "sequence"}), "List"), [])

    async def test_an_editable_list_passes(self):
        self.assertEqual(check_sequence_handles(_list({"editable": True}), "List"), [])

    async def test_a_hidden_sequence_passes(self):
        self.assertEqual(check_sequence_handles(_list(sequence_props={"visible": False}), "List"), [])

    async def test_a_form_showing_sequence_fails(self):
        arch = [{"type": "row", "content": [{"type": "column", "content": [
            {"type": "field", "name": "name"}, {"type": "field", "name": "sequence"}]}]}]
        self.assertEqual(len(check_sequence_handles(arch, "Form")), 1)

    async def test_a_forms_inline_line_columns_are_left_to_the_line_list(self):
        """An embedded editable line list turns its own sequence column into handles."""
        arch = [{"type": "field", "name": "lines", "properties": {"widget": "List"},
                 "content": [{"type": "field", "name": "sequence"}, {"type": "field", "name": "name"}]}]
        self.assertEqual(check_sequence_handles(arch, "Form"), [])

    async def test_an_inheriting_view_is_judged_against_its_roots_list(self):
        child = [{"type": "field", "name": "sequence"}]
        self.assertEqual(check_sequence_handles(child, "List", _list({"reorderable": "sequence"})), [])
        self.assertEqual(len(check_sequence_handles(child, "List", _list())), 1)
