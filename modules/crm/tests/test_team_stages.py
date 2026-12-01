# SPDX-License-Identifier: Apache-2.0
"""A lead moves only to stages its own team can see: the team's own, else a shared one.

Won, Lost and the opening stage each took the first matching stage of ANY team, so with
team pipelines a lead could land in another team's column and disappear from its own board.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestTeamStages(TestCase):
    @classmethod
    async def setUpClass(cls):
        SalesTeam = get_model("SalesTeam")
        CrmStage = get_model("CrmStage")
        cls.ours = (await SalesTeam.create(name="Stage Team Ours"))[0]
        cls.theirs = (await SalesTeam.create(name="Stage Team Theirs"))[0]
        # Another team's stages sort FIRST, so "the first matching stage" picks them.
        cls.their_new = (await CrmStage.create(name="Their New", sequence=-100, team=cls.theirs.id))[0]
        cls.their_won = (await CrmStage.create(name="Their Won", sequence=-100, is_won=True, team=cls.theirs.id))[0]
        cls.their_lost = (await CrmStage.create(name="Their Lost", sequence=-100, is_lost=True, team=cls.theirs.id))[0]
        cls.our_won = (await CrmStage.create(name="Our Won", sequence=-50, is_won=True, team=cls.ours.id))[0]

    async def _lead(self, team):
        return (await get_model("CrmLead").create(name="Team Stage Lead", team=team.id))[0]

    async def _stage_of(self, lead):
        fresh = await get_model("CrmLead").filter(id=lead.id).include_archived().first()
        return await get_model("CrmStage").filter(id=fresh.stage_id).first()

    async def test_a_new_lead_never_opens_in_another_teams_stage(self):
        stage = await self._stage_of(await self._lead(self.ours))
        self.assertNotEqual(stage.team_id, self.theirs.id)

    async def test_won_uses_the_teams_own_won_stage(self):
        lead = await self._lead(self.ours)
        await lead.action_mark_won()
        self.assertEqual((await self._stage_of(lead)).id, self.our_won.id)

    async def test_lost_falls_back_to_a_shared_stage(self):
        """Our team has no Lost stage of its own: a shared one, never theirs."""
        lead = await self._lead(self.ours)
        await lead.action_mark_lost()
        stage = await self._stage_of(lead)
        self.assertTrue(stage.is_lost)
        self.assertIsNone(stage.team_id)

    async def test_the_lost_wizard_uses_each_leads_team(self):
        lead = await self._lead(self.theirs)
        wizard = await get_model("MarkLostWizard").new({}, ctx={"active_ids": [lead.id]})
        await wizard.action_confirm()
        self.assertEqual((await self._stage_of(lead)).id, self.their_lost.id)
