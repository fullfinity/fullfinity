# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The customer statement and the follow-ups read "settled" the way the invoice does.

Same three invoices as the invoicing test (a dinar one 4 fils short, a dollar one 0.004
short, a yen one 0.4 short). The statement list and the follow-up worklist both used a fixed
cent — so the dinar customer, who owes 4 fils, was on neither, and the yen customer, whose
invoice reads Paid, was chased for 0.4 yen.

Run:
    ./fullfinity-server -c config.yaml test --module accounting -k test_money_settled_precision
"""
from datetime import date

from fullfinity.engine.base import as_company, get_model
from fullfinity.modules.invoicing.tests.test_money_settled_precision import SettlementPrecisionBase


class TestStatementAndFollowUpPrecision(SettlementPrecisionBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        for case in cls.cases.values():
            await get_model("FollowUpLevel").create(
                name="First reminder", sequence=1, delay_days=1, send_email=False,
                company=case["company"].id,
            )

    async def _on_statement(self, code):
        case = self.cases[code]
        with as_company(case["company"].id):
            wizard = await get_model("CustomerStatementData").new(
                {"company": case["company"].id, "statement_date": date.today()}
            )
            data = await wizard.action_get_customers()
        return {c["id"]: c["total_due"] for c in data["customers"]}

    async def _followed_up(self, code):
        case = self.cases[code]
        await get_model("FollowUpStatus").refresh_worklist(send=False)
        return await get_model("FollowUpStatus").filter(
            contact=case["contact"].id, company=case["company"].id
        ).exists()

    async def _assert_reads(self, code, is_open):
        case = self.cases[code]
        statement = await self._on_statement(code)
        self.assertEqual(case["contact"].id in statement, is_open, statement)
        if is_open:
            self.assertAlmostEqual(statement[case["contact"].id], case["residual"], places=6)
        self.assertEqual(await self._followed_up(code), is_open)

    async def test_dinar_four_fils_left_is_on_the_statement_and_chased(self):
        await self._assert_reads("BHD", is_open=True)

    async def test_dollar_under_half_a_cent_is_neither(self):
        await self._assert_reads("USD", is_open=False)

    async def test_yen_under_half_a_yen_is_neither(self):
        await self._assert_reads("JPY", is_open=False)
