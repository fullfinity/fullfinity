# SPDX-License-Identifier: Apache-2.0
"""An HR document belongs to its employee's company, not to whoever created it.

Time off, attendance, overtime, a contract and a payslip took the creating user's company,
so HR staff working in one company could not record any of them for an employee of another:
each write was refused as a cross-company reference (the employee belongs elsewhere). A
contract also took the user's company's currency.

Run with:
    ./fullfinity-server -c config.yaml test --module hr_payroll -k test_documents_follow_employee_company
"""

import uuid
from datetime import date, datetime

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class DocumentsFollowEmployeeCompanyTest(TestCase):
    async def setUp(self):
        await super().setUp()
        currency = await get_model("Currency").filter(name="EUR").include_archived().first()
        self.other = (await get_model("Company").create(name=f"Other Co {uuid.uuid4().hex[:4]}", currency=currency.id))[0]
        self.employee = (await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", company=self.other.id))[0]

    async def test_every_hr_document_takes_the_employees_company(self):
        Contract = get_model("Contract")
        contract = (await Contract.create(employee=self.employee.id, date_start=date(2026, 1, 1), wage=1000.0))[0]
        unpaid = (await get_model("TimeOffType").create(name=f"Unpaid {uuid.uuid4().hex[:4]}", unit="Day",
                                                         is_paid=False, allow_negative=True))[0]
        request = (await get_model("TimeOffRequest").create(employee=self.employee.id, time_off_type=unpaid.id,
                                                            date_from=date(2026, 3, 2), date_to=date(2026, 3, 2)))[0]
        attendance = (await get_model("Attendance").create(employee=self.employee.id,
                                                           check_in=datetime(2026, 3, 3, 9, 0)))[0]
        overtime = (await get_model("Overtime").create(employee=self.employee.id, date=date(2026, 3, 3), hours=2))[0]
        payslip = (await get_model("Payslip").create(employee=self.employee.id, contract=contract.id,
                                                     date_from=date(2026, 3, 1), date_to=date(2026, 3, 31)))[0]
        for record in (contract, request, attendance, overtime, payslip):
            record = await type(record).filter(id=record.id).first()
            self.assertEqual(record.company_id, self.other.id, type(record).__name__)
        contract = await Contract.filter(id=contract.id).first()
        self.assertEqual(contract.currency_id, self.other.currency_id)
