# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A salary structure's amounts are in its company's currency; a contract may pay in another.

A Fixed component's default and a Quantity × Rate component's rate are written once, on a
structure every contract of the company shares. A contract paying in euros for a dollar
company used to take them as euros: a $500 housing allowance went onto the payslip as €500.
They now cross over at the contract's rate (`Contract.template_rate`) — when the contract's
salary lines are seeded, and when a payslip reads a structure amount directly.

Here rather than in hr_payroll: exchange rates belong to invoicing, which payroll alone does
not install, and without rates there is nothing to convert at.

Run with:
    ./fullfinity-server -c config.yaml test --module hr_payroll_accounting -k test_payroll_template_currency
"""

import uuid
from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company

from fullfinity.modules.hr_payroll.tests.test_payslip_lifecycle import JAN_FROM, JAN_TO, LifecycleBase


class TestStructureAmountsInContractCurrency(LifecycleBase):
    async def setUp(self):
        await super().setUp()
        self.company = await get_user_company(None)
        await self.company.fetch_related("currency")
        Currency = get_model("Currency")
        with elevate():
            self.foreign = await (
                Currency.filter(name__neq=self.company.currency.name).include_archived().first()
            )
            if not self.foreign.active:
                await self.foreign.update(active=True)
            # 1 foreign unit = 2 home units, from before the pay period: a home amount halves.
            await get_model("CurrencyRate").create(
                currency=self.foreign.id, company=self.company.id, rate=2.0, date=date(2023, 12, 1),
            )

    async def _structure_with_template_amounts(self):
        structure = await self._structure()
        C = get_model("SalaryComponent")
        await C.create(structure=structure.id, name="Housing", code="housing", component_type="Allowance",
                       amount_type="Fixed", default_amount=500.0, sequence=20)
        await C.create(structure=structure.id, name="Shift Pay", code="shift_pay", component_type="Allowance",
                       amount_type="Quantity × Rate", quantity_code="paid_days", rate=20.0, sequence=30)
        return structure

    async def _foreign_contract(self, structure):
        employee = await get_model("Employee").create(name=f"Emp {uuid.uuid4().hex[:4]}", hire_date=date(2020, 1, 1))
        Contract = get_model("Contract")
        contract = await Contract.create(
            employee=employee.id, company=self.company.id, currency=self.foreign.id,
            date_start=date(2020, 1, 1), wage=9000, work_schedule=(await self._schedule()).id,
            salary_structure=structure.id,
        )
        contract = await Contract.filter(id=contract.id).first()
        self.assertEqual(contract.currency_id, self.foreign.id, "the contract must really pay in the foreign currency")
        await Contract.action_run([contract])
        return employee, await Contract.filter(id=contract.id).first()

    async def _line(self, contract, code):
        await contract.fetch_related("salary_lines", "salary_lines__component")
        return next(line for line in contract.salary_lines if line.component.code == code)

    async def test_a_fixed_default_is_seeded_in_the_contracts_currency(self):
        _employee, contract = await self._foreign_contract(await self._structure_with_template_amounts())
        housing = await self._line(contract, "housing")
        self.assertAlmostEqual(housing.amount, 250.0, places=2, msg="500 home units is 250 foreign — 500 is the bug")

    async def test_a_payslip_reads_a_structure_rate_in_its_own_currency(self):
        employee, contract = await self._foreign_contract(await self._structure_with_template_amounts())
        P = get_model("Payslip")
        slip = await P.create(employee=employee.id, contract=contract.id, date_from=JAN_FROM, date_to=JAN_TO)
        await P.action_compute([await P.filter(id=slip.id).first()])
        slip = await P.filter(id=slip.id).first()
        self.assertEqual(slip.currency_id, self.foreign.id)
        self.assertGreater(slip.paid_days, 0)

        lines = {line.code: line.amount for line in await get_model("PayslipLine").filter(payslip=slip.id).all()}
        # 20 home units a day is 10 foreign a day.
        self.assertAlmostEqual(lines["shift_pay"], 10.0 * slip.paid_days, places=2)
        self.assertAlmostEqual(lines["housing"], 250.0, places=2)

    async def test_a_contract_in_the_companys_currency_is_unchanged(self):
        _employee, contract = await self._contract(await self._structure_with_template_amounts())
        housing = await self._line(contract, "housing")
        self.assertAlmostEqual(housing.amount, 500.0, places=2)
