# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Churned MRR on the Overview is the amount LOST, so it reads as a positive figure.

The lost movements are logged as negative deltas, and the card showed the raw sum — "-100.00"
— compared with the default "a rise is good" direction, so more churn was drawn as a fall.
Only Net New MRR may be negative.
"""

from datetime import timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx

from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class TestOverviewChurn(SubscriptionTestBase):

    async def test_churned_mrr_is_positive_and_net_is_signed(self):
        sub = await self._make_sub(price=100.0)
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        await sub.action_churn()
        kpis = await get_model("SubscriptionOverview")._compute_all_kpis(
            env_ctx.get(), [self.company.id]
        )
        self.assertTrue(abs(kpis["churned_mrr"] - 100.0) < 1.0, kpis["churned_mrr"])
        self.assertTrue(abs(kpis["new_mrr"] - 100.0) < 1.0, kpis["new_mrr"])
        self.assertTrue(abs(kpis["net_mrr"]) < 1.0, kpis["net_mrr"])

    async def test_a_month_that_only_lost_has_a_negative_net(self):
        sub = await self._make_sub(price=100.0)
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        await sub.action_churn()
        # The gain was last period's; only the loss is in this one.
        MrrLog = get_model("SubscriptionMrrLog")
        for log in await MrrLog.filter(subscription=sub.id, event_type="New").all():
            await log.update(date=log.date - timedelta(days=400))
        kpis = await get_model("SubscriptionOverview")._compute_all_kpis(
            env_ctx.get(), [self.company.id]
        )
        self.assertGreater(kpis["churned_mrr"], 0.0)
        self.assertLess(kpis["net_mrr"], 0.0)
