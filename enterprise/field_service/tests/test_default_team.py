# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A blank Default Team resolves to the shipped team, and survives its deletion.

It used to resolve to "the first team" — whichever row came back first. Resolving by the
shipped identifier alone would open every order with no team once that one was deleted,
so the fallback is the company's oldest team, in a defined order.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestDefaultTeamResolves(TestCase):
    async def _resolved_team_id(self):
        return await get_model("Configuration").get_config("field_service_default_team")

    async def test_blank_resolves_to_the_shipped_team(self):
        shipped = await get_model("FieldServiceTeam").filter(identifier="field_service_team_default").first()
        if not shipped:
            self.skipTest("the shipped team is not seeded")
        # A newer team must not displace it.
        await get_model("FieldServiceTeam").create(name="Newer Crew")
        self.assertEqual(await self._resolved_team_id(), shipped.id)

    async def test_a_deleted_shipped_team_falls_back_to_the_oldest(self):
        Team = get_model("FieldServiceTeam")
        shipped = await Team.filter(identifier="field_service_team_default").first()
        if shipped:
            await shipped.delete()
        await Team.create(name="Fallback Crew")
        oldest = await Team.filter().order_by("id ASC").first()
        self.assertEqual(await self._resolved_team_id(), oldest.id)

        order = (await get_model("FieldServiceOrder").new({}))
        await order.fetch_related("team")
        self.assertEqual(order.team.id if order.team else None, oldest.id)
