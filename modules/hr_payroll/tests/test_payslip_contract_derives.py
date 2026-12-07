# SPDX-License-Identifier: Apache-2.0
"""A payslip's contract and currency hold however the slip was created.

The employee's running contract and its currency were filled by a form effect, so a slip
created through the API, an import or an assistant with only its employee had no contract to
compute from. Both are editable stored computes now.

Run with:
    ./fullfinity-server -c config.yaml test --module hr_payroll -k test_payslip_contract_derives
"""
import uuid
from datetime import date

from fullfinity.engine.base import get_model

from fullfinity.modules.hr_payroll.tests.test_payslip_lifecycle import JAN_FROM, JAN_TO, LifecycleBase


class TestPayslipContractDerives(LifecycleBase):

    async def _other_currency(self):
        company_currency = (await get_model("Company").filter().first()).currency_id
        return await get_model("Currency").filter(id__neq=company_currency).include_archived().first()

    async def test_an_api_slip_takes_the_running_contract_and_its_currency(self):
        emp, contract = await self._contract(await self._structure())
        currency = await self._other_currency()
        if currency:
            await get_model("Contract").update([contract], currency=currency.id)
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, date_from=JAN_FROM, date_to=JAN_TO)
        slip = await P.filter(id=slip.id).first()
        self.assertEqual(slip.contract_id, contract.id, "blank here is the slip the API made")
        if currency:
            # The slip is worked out in the payroll currency; the contract's is the one its
            # net is paid in.
            self.assertEqual(slip.pay_currency_id, currency.id)

    async def test_a_named_contract_stands(self):
        emp, contract = await self._contract(await self._structure())
        # A second, later contract that is not running.
        draft = await get_model("Contract").create(
            employee=emp.id, date_start=date(2023, 1, 1), wage=1,
        )
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=draft.id, date_from=JAN_FROM, date_to=JAN_TO)
        slip = await P.filter(id=slip.id).first()
        self.assertEqual(slip.contract_id, draft.id)

    async def test_changing_the_employee_takes_theirs_never_keeps_anothers(self):
        emp_a, contract_a = await self._contract(await self._structure())
        emp_b, contract_b = await self._contract(await self._structure())
        P = get_model("Payslip")
        slip = await P.create(employee=emp_a.id, date_from=JAN_FROM, date_to=JAN_TO)
        await P.update([await P.filter(id=slip.id).first()], employee=emp_b.id)
        self.assertEqual((await P.filter(id=slip.id).first()).contract_id, contract_b.id)

        # An employee with no running contract: the previous one's never stays.
        loner = await get_model("Employee").create(name=f"Loner {uuid.uuid4().hex[:4]}")
        await P.update([await P.filter(id=slip.id).first()], employee=loner.id)
        self.assertIsNone((await P.filter(id=slip.id).first()).contract_id)

    async def test_the_form_fills_the_contract(self):
        emp, contract = await self._contract(await self._structure())
        P = get_model("Payslip")
        on_form = await P.new({"employee": emp.id, "date_from": JAN_FROM, "date_to": JAN_TO}, False)
        on_form, changed = await on_form.trigger_ui_effects("employee")
        self.assertEqual(on_form.contract.id, contract.id)
        self.assertIn("contract", changed)
