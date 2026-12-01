# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The Tax Return offers the company's own return periods and opens on the return due next.

VAT and GST are filed by return period — monthly, quarterly (quarters staggered by the
authority) or yearly — not by the year to date. The period is a company setting a country pack
suggests (India monthly, Canada yearly, …); the Tax Return lists the recent periods and opens
on the latest one that has ended.

Run: ./fullfinity-server -c config.yaml test --module accounting -k tax_return_periods
"""

import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.invoicing.models._fiscal import recent_return_periods, return_period_bounds


class ReturnPeriodRulesTest(TestCase):
    async def test_monthly_quarterly_and_yearly(self):
        on = date(2026, 11, 23)
        self.assertEqual(return_period_bounds(on, "Monthly", "January", "December", 31),
                         (date(2026, 11, 1), date(2026, 11, 30)))
        self.assertEqual(return_period_bounds(on, "Quarterly", "January", "December", 31),
                         (date(2026, 10, 1), date(2026, 12, 31)))
        # A stagger starting in February: Nov–Jan.
        self.assertEqual(return_period_bounds(on, "Quarterly", "February", "December", 31),
                         (date(2026, 11, 1), date(2027, 1, 31)))
        # Yearly follows the fiscal year (April–March here).
        self.assertEqual(return_period_bounds(on, "Yearly", "January", "March", 31),
                         (date(2026, 4, 1), date(2027, 3, 31)))
        self.assertEqual(recent_return_periods(on, 3, "Quarterly", "March", "December", 31),
                         [(date(2026, 9, 1), date(2026, 11, 30)), (date(2026, 6, 1), date(2026, 8, 31)),
                          (date(2026, 3, 1), date(2026, 5, 31))])


class TaxReturnPeriodsTest(TestCase):
    async def _company(self, **settings):
        usd = await get_model("Currency").filter(name="USD").first()
        company = (await get_model("Company").create(name=f"Periods Co {uuid.uuid4().hex[:6]}", currency=usd.id))[0]
        for key, value in settings.items():
            await get_model("CompanyConfig").set_value(key, value, company.id)
        return company

    async def _report(self, company):
        report = await get_model("FinancialReportData").new({"report_type": "Tax Return", "company": company.id})
        return await report.action_get_data()

    async def test_the_tax_return_opens_on_the_return_due_next(self):
        company = await self._company(tax_return_period="Monthly")
        data = await self._report(company)
        today = date.today()
        expected = recent_return_periods(today, 8, "Monthly", "January", "December", 31)
        self.assertEqual([p["date_from"] for p in data["periods"]], [s.isoformat() for s, _e in expected])
        self.assertEqual(data["periods"][0]["status"], "In progress")
        last_ended = expected[1]
        self.assertEqual(data["default_period"],
                         {"date_from": last_ended[0].isoformat(), "date_to": last_ended[1].isoformat()})
