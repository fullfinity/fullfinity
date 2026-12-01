# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""An MRR movement belongs to its subscription's company.

The Overview and the reports keep to the selected companies, so a movement recorded with no
company (an import, seeded history) was counted by none of them: the demo's historical MRR read
as zero on the Overview chart while the MRR Movement report showed it."""

from datetime import date

from fullfinity.engine.base import get_model

from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class TestMrrLogCompany(SubscriptionTestBase):
    async def test_a_movement_without_a_company_takes_its_subscriptions(self):
        sub = await self._make_sub()
        log = (await get_model("SubscriptionMrrLog").create(
            date=date.today(), subscription=sub.id, event_type="New", mrr_delta=10.0,
            mrr_after=10.0))[0]
        self.assertEqual(log.company_id, sub.company_id)
        self.assertIsNotNone(log.company_id)

    async def test_an_explicit_company_is_kept(self):
        sub = await self._make_sub()
        log = (await get_model("SubscriptionMrrLog").create(
            date=date.today(), subscription=sub.id, company=sub.company_id, event_type="New",
            mrr_delta=10.0, mrr_after=10.0))[0]
        self.assertEqual(log.company_id, sub.company_id)
