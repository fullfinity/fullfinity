# SPDX-License-Identifier: Apache-2.0
"""Grouping is declared in exactly two places, and a view arch is neither of them.

There are two questions about grouping, each with one home: which fields a screen OFFERS to
group by (the search view's `group` nodes) and which of them is ON when it opens
(`action_ctx.view.groups`, naming one of those identifiers).

A `group_by` on a Kanban arch is a second answer to the second question, and it never worked —
nothing read it. Around twenty views spent years asking for lanes and rendering as card grids,
which looks deliberate and so was never reported. Deleting them was the fix, not wiring them
up: a Kanban is not a board, and a card grid is a perfectly good Kanban. Turning one into a
lane board is a product decision with a consequence — the action's groups feed the SHARED
filter context, so the screen's LIST opens grouped too.

Nothing raises when a view declares one, which is exactly why it went unnoticed for years.
"""

import pathlib

from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import check_kanban_grouping


class KanbanGroupingGateTest(TestCase):
    async def test_no_view_declares_its_own_default_grouping(self):
        # .../fullfinity/modules/core/tests/<file> -> the repo root, five levels up.
        repo_root = str(pathlib.Path(__file__).resolve().parents[4])
        violations = check_kanban_grouping(repo_root)
        self.assertEqual(
            violations,
            [],
            "A Kanban arch declares `group_by`, which nothing reads — delete it, or put the "
            "grouping on the action:\n" + "\n".join(violations),
        )
