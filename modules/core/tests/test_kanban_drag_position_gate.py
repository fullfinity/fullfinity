# SPDX-License-Identifier: Apache-2.0
"""A board the user shapes by hand has to be able to REMEMBER the shape.

A Kanban whose `drag_fields` names a ManyToOne to an ORDERED lane model (one with a
`sequence` — a stage list) is a pipeline: cards are moved between lanes and placed within
them. The board writes the lane on drop and the position through the resequence endpoint,
but the position can only land in a `sequence` field on the card's model. Without one the
drop completes, the toast says "updated", and the next read sorts the lane by creation
order — the card the user just placed slides somewhere else. Nothing raised; four shipped
pipelines (leads, tickets, applicants, maintenance requests) did this for as long as they
existed.

Two halves, one rule: `UiView._validate_view` against the live registry at save (a
third-party module that never runs the build gate), and `check --only views` from source.
"""

import pathlib

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import check_kanban_drag_positions


def _board(drag_fields):
    return [{"type": "row", "drag_fields": drag_fields, "content": [{"type": "field", "name": "id"}]}]


class KanbanDragPositionGateTest(TestCase):
    """`FkMenuGroup` has no `sequence`; its `ui_menu` points at UiMenu, which orders its rows
    by one, and its `group` points at Group, which does not."""

    async def _make(self, identifier, model, arch):
        UiView = get_model("UiView")
        return await UiView.create(
            name=identifier, identifier=identifier, type="Kanban", model=model, arch=arch,
        )

    async def test_a_pipeline_without_a_position_is_rejected(self):
        with self.assertRaises(UserError) as caught:
            await self._make("probe_kanban_no_position", "FkMenuGroup", _board(["ui_menu"]))
        self.assertIn("sequence", str(caught.exception))

    async def test_a_grid_over_an_unordered_lane_model_is_accepted(self):
        view = await self._make("probe_kanban_grid", "FkMenuGroup", _board(["group"]))
        self.assertIsNotNone(view)

    async def test_a_pipeline_whose_model_has_a_position_is_accepted(self):
        view = await self._make("probe_kanban_positioned", "UiMenu", _board(["parent"]))
        self.assertIsNotNone(view)

    async def test_the_tree_is_clean(self):
        # .../fullfinity/modules/core/tests/<file> -> the repo root, five levels up.
        repo_root = str(pathlib.Path(__file__).resolve().parents[4])
        violations = check_kanban_drag_positions(repo_root)
        self.assertEqual(
            violations,
            [],
            "A Kanban pipeline cannot keep a dropped card's position:\n" + "\n".join(violations),
        )
