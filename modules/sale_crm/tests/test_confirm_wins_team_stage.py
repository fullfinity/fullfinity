# SPDX-License-Identifier: Apache-2.0
"""Confirming an order wins its opportunity in the lead's OWN team's Won stage.

The bridge used to answer "which Won stage" a second time — the first `is_won` stage of
any team — so with Sales installed a confirmed order moved the lead into another team's
pipeline. It now asks the one resolver CRM uses. Confirming never fails on the pipeline's
setup: a team with no Won stage at all still records the win as its probability.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestConfirmWinsTeamStage(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        SalesTeam = get_model("SalesTeam")
        CrmStage = get_model("CrmStage")
        cls.ours = (await SalesTeam.create(name="Confirm Team Ours"))[0]
        cls.theirs = (await SalesTeam.create(name="Confirm Team Theirs"))[0]
        # Sorts first, so "the first Won stage" would pick it.
        cls.their_won = (
            await CrmStage.create(name="Their Won", sequence=-100, is_won=True, team=cls.theirs.id)
        )[0]
        cls.contact = (await get_model("Contact").create(name="Confirm Wins Customer"))[0]
        product = (await get_model("Product").create(name="Confirm Wins Product", track_inventory=False))[0]
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def _confirm_for(self, team):
        lead = (
            await get_model("CrmLead").create(
                name="Confirm Wins Lead", type="Opportunity", contact=self.contact.id, team=team.id
            )
        )[0]
        order = (await get_model("SaleOrder").create(contact=self.contact.id, opportunity=lead.id))[0]
        await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", description="Confirm Wins Product",
            product_variant=self.variant.id, quantity=1, unit_price=100.0,
        )
        await order.action_confirm()
        return await get_model("CrmLead").filter(id=lead.id).include_archived().first()

    async def test_the_win_lands_in_the_leads_own_team_stage(self):
        our_won = (
            await get_model("CrmStage").create(name="Our Won", sequence=-50, is_won=True, team=self.ours.id)
        )[0]
        lead = await self._confirm_for(self.ours)
        self.assertEqual(lead.stage_id, our_won.id)
        self.assertEqual(lead.probability, 100)

    async def test_a_team_with_no_won_stage_still_confirms(self):
        CrmStage = get_model("CrmStage")
        # No shared Won stage and none of our own (rolled back with the test).
        await CrmStage.filter(is_won=True, team=None).update(is_won=False)
        before = (await get_model("CrmLead").create(name="Stage Probe", team=self.ours.id))[0]
        lead = await self._confirm_for(self.ours)
        self.assertEqual(lead.probability, 100)
        self.assertNotEqual(lead.stage_id, self.their_won.id)
        self.assertEqual(lead.stage_id, (await get_model("CrmLead").filter(id=before.id).first()).stage_id)
