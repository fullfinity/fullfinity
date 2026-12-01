# SPDX-License-Identifier: Apache-2.0
"""The Campaign Analytics cards count the campaigns sent in the chosen period, compare them with
the period before, and Campaigns Sent opens exactly the campaigns it counted."""
from datetime import timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class CampaignOverviewPeriodTest(TestCase):
    async def _overview(self):
        return await get_model("CampaignOverview").new({}, True, ctx={"default_period": "Last 30 Days"})

    async def _sent(self, name, when):
        Campaign = get_model("Campaign")
        camp = (await Campaign.create(name=name, subject=name, from_email="news@acme.com"))[0]
        await camp.update(state="Sent", sent_at=when)
        return camp

    async def test_campaigns_sent_is_for_the_period_and_opens_what_it_counted(self):
        before = await self._overview()
        recent = await self._sent("Sent lately", utc_now())
        earlier = await self._sent("Sent earlier", utc_now() - timedelta(days=40))

        after = await self._overview()
        self.assertEqual(after.campaigns_sent, before.campaigns_sent + 1)
        self.assertEqual(after.campaigns_sent_before, before.campaigns_sent_before + 1)

        action = await after.action_view_campaigns()
        opened = {r.id for r in await get_model("Campaign").filter(eval_q(action["global_filter"])).all()}
        self.assertIn(recent.id, opened)
        self.assertNotIn(earlier.id, opened)
        self.assertEqual(len(opened), after.campaigns_sent)

    async def test_changing_the_period_recomputes_the_figures(self):
        overview = await self._overview()
        overview.period = "This Year"
        await overview.on_period_change()
        self.assertIsNotNone(overview.open_rate_before)
