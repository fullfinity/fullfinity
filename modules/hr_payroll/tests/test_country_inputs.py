# SPDX-License-Identifier: Apache-2.0
"""What a country's payroll rules read that the contract wage alone cannot answer.

- `period` and `si_registration` are dates as YYYYMMDD numbers, so a rate that changes on a
  date is a rate TABLE keyed on them — Saudi GOSI's July steps, Bahrain's yearly increase.
- `is_resignation` lets an end-of-service award depend on why employment ended.
- A settlement structure reads the contract's own figures (its basic) under their codes —
  without them an end-of-service award had to guess basic as a share of the wage.

Run with:
    ./fullfinity-server -c config.yaml test --module hr_payroll -k test_country_inputs
"""

import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.modules.hr_payroll.tests.test_hr_payroll import PayrollBase


class CountryInputsTest(PayrollBase):
    async def _structure_with(self, *components):
        S = get_model("SalaryStructure")
        C = get_model("SalaryComponent")
        st = await S.create(name=f"Inputs {uuid.uuid4().hex[:4]}")
        for seq, (code, comp_type, amount_type, formula) in enumerate(components, start=1):
            await C.create(structure=st.id, name=code, code=code, component_type=comp_type,
                           amount_type=amount_type, formula=formula, sequence=seq * 10)
        return await S.filter(id=st.id).prefetch_related("components").first()

    async def _lines(self, slip_id):
        slip = await get_model("Payslip").filter(id=slip_id).prefetch_related("lines").first()
        return {line.code: line.amount for line in slip.lines}

    async def test_a_rate_that_changes_on_a_date_is_read_from_a_table(self):
        table = (await get_model("TaxBracketTable").create(
            name="Stepped rate", code=f"step_{uuid.uuid4().hex[:6]}", mode="Piecewise",
        ))[0]
        Bracket = get_model("TaxBracket")
        await Bracket.create(table=table.id, from_amount=0, to_amount=20240630, formula="9", sequence=10)
        await Bracket.create(table=table.id, from_amount=20240630, to_amount=0, formula="10", sequence=20)
        st = await self._structure_with(
            ("basic", "Base", "Code", "wage"),
            ("rate_now", "Deduction", "Code", f"{table.code}(period)"),
            ("rate_joined", "Deduction", "Code", f"{table.code}(si_registration)"),
        )
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st)
        await emp.update(social_insurance_date=date(2023, 5, 1))
        slip = await self._payslip(emp, contract)              # January 2024
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        lines = await self._lines(slip.id)
        self.assertEqual((lines["rate_now"], lines["rate_joined"]), (9.0, 9.0))

        later = await P.create(employee=emp.id, contract=contract.id, date_from=date(2024, 7, 1), date_to=date(2024, 7, 31))
        await emp.update(social_insurance_date=date(2024, 7, 3))
        await P.action_compute([await P.filter(id=later.id).first()])
        lines = await self._lines(later.id)
        self.assertEqual((lines["rate_now"], lines["rate_joined"]), (10.0, 10.0))

    async def test_an_award_depends_on_why_employment_ended(self):
        st = await self._structure_with(("award", "Allowance", "Code", "1000 * (1 - is_resignation) + 300 * is_resignation"))
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st)
        P = get_model("Payslip")
        awards = {}
        for reason in ("Termination by Employer", "Resignation"):
            slip = await P.create(employee=emp.id, contract=contract.id, date_from=date(2024, 1, 31), date_to=date(2024, 1, 31),
                                  settlement_type="Termination", salary_structure=st.id, departure_reason=reason)
            await P.action_compute([await P.filter(id=slip.id).first()])
            awards[reason] = (await self._lines(slip.id))["award"]
        self.assertEqual(awards, {"Termination by Employer": 1000.0, "Resignation": 300.0})

    async def test_a_settlement_reads_the_contracts_own_basic(self):
        pay = await self._structure_with(("basic", "Base", "Fixed", None), ("housing", "Allowance", "Fixed", None))
        award = await self._structure_with(("eos", "Allowance", "Code", "basic * 2"))
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, pay, wage=7000)
        Line = get_model("ContractSalaryLine")
        components = {c.code: c for c in pay.components}
        await Line.create(contract=contract.id, component=components["basic"].id, amount=5000)
        await Line.create(contract=contract.id, component=components["housing"].id, amount=2000)
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=contract.id, date_from=date(2024, 1, 31), date_to=date(2024, 1, 31),
                              settlement_type="Termination", salary_structure=award.id)
        await P.action_compute([await P.filter(id=slip.id).first()])
        self.assertEqual((await self._lines(slip.id))["eos"], 10000.0)    # the contract's basic, not a share of 7,000

    async def test_service_before_a_date_is_the_part_of_the_tenure_that_falls_before_it(self):
        st = await self._structure_with(("before", "Allowance", "Code", "service_years_before(20240301) * 1000"))
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st)
        await emp.update(hire_date=date(2020, 3, 1))
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=contract.id, date_from=date(2026, 3, 1), date_to=date(2026, 3, 1),
                              settlement_type="Termination", salary_structure=st.id)
        await P.action_compute([await P.filter(id=slip.id).first()])
        self.assertEqual((await self._lines(slip.id))["before"], 4000.0)     # 1 Mar 2020 – 1 Mar 2024
        slip = await P.create(employee=emp.id, contract=contract.id, date_from=date(2022, 3, 1), date_to=date(2022, 3, 1),
                              settlement_type="Termination", salary_structure=st.id)
        await P.action_compute([await P.filter(id=slip.id).first()])
        self.assertEqual((await self._lines(slip.id))["before"], 2000.0)     # left before the date: all of it

