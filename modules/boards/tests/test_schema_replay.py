# SPDX-License-Identifier: Apache-2.0
"""Fixture for the boards `complex` ledger entry: BoardLabel.color index -> hex."""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.boards.migrations import board_label_color_to_hex


class BoardLabelColorToHexTest(TestCase):
    """A tag colour stored as a palette INDEX becomes the swatch's hex."""

    async def test_index_becomes_hex(self):
        async def make():
            company = await get_model("Company").filter().first()
            board = (await get_model("Board").create(name="Replay", company=company.id))[0]
            return (await get_model("BoardLabel").create(name="Replay", board=board.id))[0]

        await self.assert_palette_index_hook(board_label_color_to_hex, "BoardLabel", make)
