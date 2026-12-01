# SPDX-License-Identifier: Apache-2.0
"""A column's Card Limit is a work-in-progress limit: it WARNS, it never refuses.

The setting and the field were on screen for a long time with nothing reading them — a
limit typed in changed nothing anywhere. The board now reads two fields off the column rows
it already fetches (`column_limit` on the kanban arch): `card_limit`, the limit it applies,
and `card_count`, how many cards the column holds. Over the limit, the column is tinted and
reads "count / limit", and a move that tips it over is announced — but the move lands.

The silent halves pinned here: `card_limit` follows the Column Card Limits setting (off →
no limit drawn at all, whatever a column says), the board's own request carries both fields,
a card can always be moved into a full column, and a misspelt `column_limit` field — which
would simply draw nothing — is refused when the view is saved.

Run with:
    ./fullfinity-server -c config.yaml test --module boards -k test_column_limits
"""

import json

from fullfinity.engine.api.api import QueryPayload
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.testing import TestCase


class TestColumnCardLimits(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        Column = get_model("BoardColumn")
        Card = get_model("BoardCard")
        company = await get_model("Company").filter().first()
        cls.board = (await get_model("Board").create(name="WIP Board", company=company.id))[0]
        cls.todo = (await Column.create(name="To Do", board=cls.board.id, sequence=10))[0]
        cls.doing = (
            await Column.create(name="Doing", board=cls.board.id, sequence=20, wip_limit=2)
        )[0]
        await Card.create(
            [{"name": f"WIP {i}", "board": cls.board.id, "column": cls.doing.id} for i in range(2)]
        )
        cls.waiting = (
            await Card.create(name="Waiting", board=cls.board.id, column=cls.todo.id)
        )[0]

    async def _limits(self, on):
        conf = await get_model("Configuration").new({"boards_use_card_limits": on})
        await conf.action_save()

    async def _column(self):
        return await get_model("BoardColumn").filter(id=self.doing.id).first()

    async def test_the_limit_applies_only_while_the_setting_is_on(self):
        await self._limits(False)
        self.assertEqual(
            (await self._column()).card_limit,
            0,
            "with Column Card Limits off, a column's Card Limit must draw nothing",
        )
        await self._limits(True)
        self.assertEqual((await self._column()).card_limit, 2)

    async def test_the_boards_own_request_carries_the_limit_and_the_count(self):
        """What the board reads is the group rows of /api/view-data — both fields must be
        in them, or the board draws no limit and nothing says why."""
        from fullfinity.modules.core.routes.screen_data import (
            ScreenDataController,
            ViewDataPayload,
        )

        await self._limits(True)
        query = QueryPayload(
            filter_str=f"Q(board={self.board.id})",
            group_fields=[{"field": "column"}],
            empty_groups=True,
            group_filter=f"Q(board__id={self.board.id})",
            limit=0,
            fields=["name"],
        )
        response = await ScreenDataController(request=None).view_data(
            None, "BoardCard", ViewDataPayload(query=query, group_model="BoardColumn")
        )
        rows = {row["id"]: row for row in json.loads(bytes(response.body))["group_meta"]}
        self.assertEqual(rows[self.doing.id]["card_limit"], 2)
        self.assertEqual(rows[self.doing.id]["card_count"], 2)
        self.assertEqual(rows[self.todo.id]["card_limit"], 0)

    async def test_a_full_column_still_takes_a_card(self):
        """A WIP limit is a signal that work is piling up, not a lock on the column."""
        await self._limits(True)
        await self.waiting.update(column=self.doing.id)
        column = await self._column()
        self.assertEqual(column.card_count, 3)
        self.assertGreater(column.card_count, column.card_limit)

    async def test_a_misspelt_limit_field_is_refused_at_save(self):
        UiView = get_model("UiView")
        arch = [{
            "type": "row",
            "drag_fields": ["column"],
            "column_limit": {"limit": "wip_limmit", "count": "card_count"},
            "content": [{"type": "field", "name": "name"}],
        }]
        with self.assertRaises(UserError) as caught:
            await UiView.create(
                name="probe_wip_typo", identifier="probe_wip_typo", type="Kanban",
                model="BoardCard", arch=arch,
            )
        self.assertIn("wip_limmit", str(caught.exception))
