# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Fixtures for the field_service `complex` ledger entries: tag and team colour index -> hex."""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.field_service.migrations import (
    field_service_tag_color_to_hex,
    field_service_team_color_to_hex,
)


class FieldServiceColorToHexTest(TestCase):
    """A colour stored as a palette INDEX becomes the swatch's hex."""

    async def test_tag_index_becomes_hex(self):
        async def make():
            return (await get_model("FieldServiceTag").create(name="Replay"))[0]
        await self.assert_palette_index_hook(field_service_tag_color_to_hex, "FieldServiceTag", make)

    async def test_team_index_becomes_hex(self):
        async def make():
            company = await get_model("Company").filter().first()
            return (await get_model("FieldServiceTeam").create(name="Replay", company=company.id))[0]
        await self.assert_palette_index_hook(field_service_team_color_to_hex, "FieldServiceTeam", make)
