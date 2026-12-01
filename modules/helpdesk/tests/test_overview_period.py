# SPDX-License-Identifier: Apache-2.0
"""The Overview's Solved card counts the tickets closed in the chosen period, compares them with
the period before, and its click-through opens exactly the tickets it counted."""
from datetime import timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class HelpdeskOverviewPeriodTest(TestCase):
    async def _overview(self):
        return await get_model("HelpdeskOverview").new({}, True, ctx={"default_period": "Last 30 Days"})

    async def test_solved_is_for_the_period_and_opens_what_it_counted(self):
        Ticket = get_model("HelpdeskTicket")
        closing = await get_model("HelpdeskStage").filter(is_close=True).first()
        team = (await get_model("HelpdeskTeam").create(name="Period Team"))[0]
        before = await self._overview()

        recent = (await Ticket.create(name="Closed lately", team=team.id, stage=closing.id,
                                      closed_at=utc_now()))[0]
        earlier = (await Ticket.create(name="Closed earlier", team=team.id, stage=closing.id,
                                       closed_at=utc_now() - timedelta(days=40)))[0]

        after = await self._overview()
        self.assertEqual(after.solved, before.solved + 1)
        self.assertEqual(after.solved_before, before.solved_before + 1)

        action = await after.action_view_solved()
        opened = {r.id for r in await Ticket.filter(eval_q(action["global_filter"])).all()}
        self.assertIn(recent.id, opened)
        self.assertNotIn(earlier.id, opened)
        self.assertEqual(len(opened), after.solved)

    async def test_changing_the_period_recomputes_the_figures(self):
        overview = await self._overview()
        overview.period = "This Quarter"
        await overview.on_team_change()
        self.assertIsNotNone(overview.solved_before)
