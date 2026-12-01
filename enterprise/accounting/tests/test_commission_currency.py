# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A commission rule's thresholds are shown in its plan's currency.

The plan's currency is computed, not stored (a plan shared by the group is in the reader's
company's currency), and a rule reads it through `plan__currency`. Loading a computed
relation by `fetch_related` used to select a column that does not exist and answer None for
every row, so a rule opened from its plan showed Minimum/Maximum Amount with no currency.

Run:
    ./fullfinity-server -c config.yaml test --module accounting -k test_commission_currency
"""

from fullfinity.engine.api.api import build_record_payload
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class CommissionRuleCurrencyTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.company = await get_model("Company").filter().first()
        await self.company.fetch_related("currency")
        plan = (await get_model("CommissionPlan").create(name="Rule currency plan", company=self.company.id))[0]
        rule = (await get_model("CommissionRule").create(
            name="Over 1,000", plan=plan.id, commission_type="Percentage", rate=5, min_amount=1000,
        ))[0]
        self.plan_id, self.rule_id = plan.id, rule.id

    async def test_a_plans_computed_currency_loads_through_fetch_related(self):
        plan = await get_model("CommissionPlan").filter(id=self.plan_id).with_fields("name").first()
        await plan.fetch_related("currency")
        self.assertIsNotNone(plan.currency, "a computed relation must be computed when it is fetched, not read as a missing column")
        self.assertEqual(plan.currency.id, self.company.currency.id)

    async def test_a_rule_reads_its_plans_currency(self):
        rule = await get_model("CommissionRule").filter(id=self.rule_id).with_fields("name").first()
        await rule.fetch_related("currency")
        self.assertEqual(rule.currency.id, self.company.currency.id)

    async def test_the_rule_form_receives_the_currency(self):
        payload = await build_record_payload(
            "CommissionRule", self.rule_id, ["plan", "name", "currency", "min_amount", "max_amount"],
        )
        self.assertEqual((payload.get("currency") or {}).get("id"), self.company.currency.id)
