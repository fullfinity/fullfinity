# SPDX-License-Identifier: Apache-2.0
"""Fixture for the crm `complex` ledger entry: CrmTag.color index -> hex."""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.crm.migrations import crm_tag_color_to_hex


class CrmTagColorToHexTest(TestCase):
    """A tag colour stored as a palette INDEX becomes the swatch's hex."""

    async def test_index_becomes_hex(self):
        async def make():
            return (await get_model("CrmTag").create(name="Replay"))[0]

        await self.assert_palette_index_hook(crm_tag_color_to_hex, "CrmTag", make)
