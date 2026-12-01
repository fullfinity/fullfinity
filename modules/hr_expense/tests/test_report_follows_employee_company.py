# SPDX-License-Identifier: Apache-2.0
"""An expense report belongs to its employee's company, not to whoever created it.

Run with:
    ./fullfinity-server -c config.yaml test --module hr_expense -k test_report_follows_employee_company
"""

import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class ReportFollowsEmployeeCompanyTest(TestCase):
    async def test_the_report_takes_the_employees_company(self):
        currency = await get_model("Currency").filter(name="EUR").include_archived().first()
        other = (await get_model("Company").create(name=f"Other Co {uuid.uuid4().hex[:4]}", currency=currency.id))[0]
        employee = (await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", company=other.id))[0]
        report = (await get_model("ExpenseReport").create(name="Trip", employee=employee.id, date=date(2026, 3, 9)))[0]
        report = await get_model("ExpenseReport").filter(id=report.id).first()
        self.assertEqual(report.company_id, other.id)
