# SPDX-License-Identifier: Apache-2.0
"""A list of a hand-ordered model is reordered by dragging — the ordering number is never a column.

A model whose default order leads with `sequence` (stages, categories, checks) is ordered by hand,
so its top-level list gets `reorderable: sequence` at composition and the client draws a drag
handle in place of the number. It kept being authored as a raw "Sequence" column because the list
had to opt in by hand. A model merely HAVING a sequence but ordered otherwise is left alone, and an
explicit `reorderable` on the arch always wins.
"""
from fullfinity.engine.action_builder import process_views
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_defaults import list_reorder_field


def _list(**root):
    return [dict({"content": [{"type": "field", "name": "sequence"}, {"type": "field", "name": "name"}]}, **root)]


class TestListReorderDefault(TestCase):
    async def test_a_hand_ordered_model_gets_the_drag_handle(self):
        self.assertEqual(list_reorder_field(get_model("UiMenu")), "sequence")
        arch, _fields = await process_views(_list(), view_model="UiMenu", view_type="List")
        self.assertEqual(arch[0]["reorderable"], "sequence")

    async def test_a_model_ordered_otherwise_is_left_alone(self):
        self.assertIsNone(list_reorder_field(get_model("Contact")))

    async def test_an_explicit_choice_wins(self):
        arch, _fields = await process_views(_list(reorderable=False), view_model="UiMenu", view_type="List")
        self.assertIs(arch[0]["reorderable"], False)
