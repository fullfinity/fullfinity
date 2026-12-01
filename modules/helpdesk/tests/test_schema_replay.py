# SPDX-License-Identifier: Apache-2.0
"""Fixture for the helpdesk `complex` ledger entry: HelpdeskTag.color index -> hex."""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.helpdesk.migrations import helpdesk_tag_color_to_hex


class HelpdeskTagColorToHexTest(TestCase):
    """A tag colour stored as a palette INDEX becomes the swatch's hex."""

    async def test_index_becomes_hex(self):
        async def make():
            return (await get_model("HelpdeskTag").create(name="Replay"))[0]

        await self.assert_palette_index_hook(helpdesk_tag_color_to_hex, "HelpdeskTag", make)
