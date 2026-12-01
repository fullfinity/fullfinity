# SPDX-License-Identifier: Apache-2.0
"""
Mark Won / Mark Lost disappear once the deal is already closed that way.

Both buttons were gated only on `Q(type='Opportunity')`, so a deal sitting in the Won
stage still offered "Mark Won" — an action whose whole body is "move it to the Won
stage". Same for a lost deal and "Mark Lost". The rule now also reads the stage's own
`is_won`/`is_lost` flag through the relation.

The `__neq=True` shape matters and is asserted here: the client's `eq` is strict
identity, so `Q(stage__is_won=False)` would read an unhydrated stage on an unsaved
record as "not false" and hide the button on a brand-new opportunity.

Run with:
    ./fullfinity-server -c config.yaml test --module crm -k "test_close_buttons_hidden_when_closed"
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestCloseButtonsHiddenWhenClosed(TestCase):
    async def _button_rule(self, anchor):
        """The `visible` Q-expression of one actionButton on the pipeline form."""
        view = await get_model("UiView").filter(identifier="pipeline_form_view").first()
        self.assertIsNotNone(view, "the pipeline form view must be installed")
        nodes = [
            n
            for n in view.arch
            if isinstance(n, dict) and n.get("type") == "actionButton" and n.get("anchor") == anchor
        ]
        self.assertEqual(len(nodes), 1, f"exactly one {anchor} button on the pipeline form")
        rule = nodes[0]["properties"].get("visible")
        self.assertIsInstance(rule, str, f"{anchor} must carry a Q-expression visibility rule")
        return rule

    async def _leads_matching(self, rule):
        """Ids of the leads the rule would show the button on."""
        from fullfinity.engine.Q import D, Q
        from fullfinity.engine.q_expression_utils import eval_q

        q = eval_q(rule, {"__builtins__": {}, "Q": Q, "D": D})
        return await get_model("CrmLead").filter(q).values_list("id", flat=True).all()

    async def _lead_in_stage(self, name, stage_identifier):
        stage = await get_model("CrmStage").filter(identifier=stage_identifier).first()
        self.assertIsNotNone(stage, f"{stage_identifier} ships in the module's data")
        return await get_model("CrmLead").create(
            name=name, type="Opportunity", stage=stage.id, active=True
        )

    async def test_mark_won_is_gone_on_a_won_deal(self):
        won = await self._lead_in_stage("Already Won", "crm_stage_won")
        open_deal = await self._lead_in_stage("Still Negotiating", "crm_stage_negotiation")

        shown_on = await self._leads_matching(await self._button_rule("action_mark_won"))

        self.assertNotIn(won.id, shown_on, "Mark Won must not offer to win an already-won deal")
        self.assertIn(open_deal.id, shown_on, "an open opportunity can still be won")

    async def test_mark_lost_is_gone_on_a_lost_deal(self):
        lost = await self._lead_in_stage("Already Lost", "crm_stage_lost")
        open_deal = await self._lead_in_stage("Open Deal", "crm_stage_proposal")

        shown_on = await self._leads_matching(await self._button_rule("action_mark_lost"))

        self.assertNotIn(lost.id, shown_on, "Mark Lost must not offer to lose an already-lost deal")
        self.assertIn(open_deal.id, shown_on, "an open opportunity can still be lost")

    async def test_a_lead_is_offered_neither(self):
        """Both buttons stay opportunity-only — a Lead gets Convert, not a close action."""
        lead = await get_model("CrmLead").create(name="Raw Lead", type="Lead", active=True)

        for anchor in ("action_mark_won", "action_mark_lost"):
            shown_on = await self._leads_matching(await self._button_rule(anchor))
            self.assertNotIn(lead.id, shown_on, f"{anchor} is for opportunities only")

    async def test_rules_read_the_stage_flag_as_neq_true(self):
        """`=False` would hide the button on an unsaved record (strict `eq` vs a null stage)."""
        self.assertIn("stage__is_won__neq=True", await self._button_rule("action_mark_won"))
        self.assertIn("stage__is_lost__neq=True", await self._button_rule("action_mark_lost"))
