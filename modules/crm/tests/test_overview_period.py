# SPDX-License-Identifier: Apache-2.0
"""The Overview's Won card counts the opportunities won in the chosen period, compares them with
the period before, and its click-through opens exactly the opportunities it counted."""
from datetime import timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class CrmOverviewPeriodTest(TestCase):
    async def _overview(self):
        return await get_model("CrmOverview").new({}, True, ctx={"default_period": "Last 30 Days"})

    async def test_won_is_for_the_period_and_opens_what_it_counted(self):
        Lead = get_model("CrmLead")
        stage = await get_model("CrmStage").filter(is_won=True).first()
        before = await self._overview()

        recent = (await Lead.create(name="Won lately", type="Opportunity", stage=stage.id))[0]
        earlier = (await Lead.create(name="Won earlier", type="Opportunity", stage=stage.id))[0]
        await recent.update(date_stage_changed=utc_now())
        await earlier.update(date_stage_changed=utc_now() - timedelta(days=40))

        after = await self._overview()
        self.assertEqual(after.won, before.won + 1)
        self.assertEqual(after.won_before, before.won_before + 1)

        action = await after.action_view_won()
        opened = {r.id for r in await Lead.filter(eval_q(action["global_filter"])).all()}
        self.assertIn(recent.id, opened)
        self.assertNotIn(earlier.id, opened)
        self.assertEqual(len(opened), after.won)

    async def test_changing_the_period_recomputes_the_figures(self):
        overview = await self._overview()
        overview.period = "This Year"
        await overview.on_user_change()
        self.assertIsNotNone(overview.won_before)
