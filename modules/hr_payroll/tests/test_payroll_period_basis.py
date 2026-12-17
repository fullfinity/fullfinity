# SPDX-License-Identifier: Apache-2.0
"""A draft payslip shows its basis before Compute, and a pay run pays the people in its
scope whose contract covers its period."""
import uuid
from datetime import date

from fullfinity.engine.base import get_model

from fullfinity.modules.hr_payroll.tests.test_hr_payroll import JAN_FROM, JAN_TO, PayrollBase


class TestDraftBasis(PayrollBase):
    async def test_basis_follows_the_employee_and_period_before_compute(self):
        sched = await self._weekday_schedule()
        st = await self._structure()
        emp, contract = await self._running_contract(sched, st)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.state, "Draft")
        self.assertEqual(fresh.working_days, 23.0)   # January 2024's weekdays
        self.assertEqual(fresh.paid_days, 23.0)

        await fresh.update(date_to=date(2024, 1, 12))   # first two weeks only
        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.working_days, 10.0)

    async def test_overtime_is_on_the_draft_and_follows_its_period(self):
        sched = await self._weekday_schedule()
        st = await self._structure()
        emp, contract = await self._running_contract(sched, st)
        cat = await get_model("OvertimeCategory").create(
            name=f"N {uuid.uuid4().hex[:4]}", code=f"n{uuid.uuid4().hex[:4]}", multiplier=1.5,
            company=contract.company_id,
        )
        OT = get_model("Overtime")
        claim = await OT.create(employee=emp.id, date=date(2024, 1, 20), hours=5, category=cat.id,
                                state="Approved", company=contract.company_id)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.overtime_hours, 5.0)
        await fresh.fetch_related("overtime_claims")
        self.assertEqual([o.id for o in fresh.overtime_claims], [claim.id])

        # Moved to a period the claim is not in: it is let go, so another payslip may pay it.
        await fresh.update(date_to=date(2024, 1, 15))
        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.overtime_hours, 0.0)
        self.assertIsNone((await OT.filter(id=claim.id).first()).payslip_id)


class TestCancelReleasesOvertime(PayrollBase):
    async def test_a_cancelled_payslip_hands_its_overtime_to_the_one_that_redoes_it(self):
        sched = await self._weekday_schedule()
        st = await self._structure()
        emp, contract = await self._running_contract(sched, st)
        cat = await get_model("OvertimeCategory").create(
            name=f"N {uuid.uuid4().hex[:4]}", code=f"n{uuid.uuid4().hex[:4]}", multiplier=1.5,
            company=contract.company_id,
        )
        OT = get_model("Overtime")
        claim = await OT.create(employee=emp.id, date=date(2024, 1, 20), hours=5, category=cat.id,
                                state="Approved", company=contract.company_id)
        P = get_model("Payslip")
        first = await self._payslip(emp, contract)
        await P.action_compute([await P.filter(id=first.id).first()])
        await P.action_lock([await P.filter(id=first.id).first()])
        await P.action_cancel([await P.filter(id=first.id).first()])
        self.assertIsNone((await OT.filter(id=claim.id).first()).payslip_id)

        redo = await self._payslip(emp, contract)
        self.assertEqual((await P.filter(id=redo.id).first()).overtime_hours, 5.0)
        self.assertEqual((await OT.filter(id=claim.id).first()).payslip_id, redo.id)

        # The cancelled one, reset and computed again, finds the claim taken and pays none.
        await P.action_reset_to_draft([await P.filter(id=first.id).first()])
        await P.action_compute([await P.filter(id=first.id).first()])
        self.assertEqual((await P.filter(id=first.id).first()).overtime_hours, 0.0)
        self.assertEqual((await OT.filter(id=claim.id).first()).payslip_id, redo.id)


class TestRunScope(PayrollBase):
    async def _run(self, company_id, **vals):
        Run = get_model("PayslipRun")
        run = await Run.create(name=f"Run {uuid.uuid4().hex[:4]}", date_from=JAN_FROM, date_to=JAN_TO,
                               company=company_id, **vals)
        await Run.action_generate([await Run.filter(id=run.id).first()])
        return {s.employee_id for s in await get_model("Payslip").filter(run=run.id).all()}

    async def test_departments_and_employees_limit_who_is_paid(self):
        sched = await self._weekday_schedule()
        st = await self._structure()
        emp_a, contract = await self._running_contract(sched, st)
        emp_b, _ = await self._running_contract(sched, st)
        emp_c, _ = await self._running_contract(sched, st)
        dept = await get_model("Department").create(name=f"Dept {uuid.uuid4().hex[:4]}")
        await emp_a.update(department=dept.id)
        company = contract.company_id

        everyone = await self._run(company)
        self.assertTrue({emp_a.id, emp_b.id, emp_c.id} <= everyone)

        self.assertEqual(await self._run(company, departments=[["link", [dept.id]]]), {emp_a.id})
        self.assertEqual(await self._run(company, employees=[["link", [emp_b.id]]]), {emp_b.id})
        self.assertEqual(
            await self._run(company, departments=[["link", [dept.id]]], employees=[["link", [emp_c.id]]]),
            {emp_a.id, emp_c.id},
        )

    async def test_contracts_are_chosen_by_the_period_not_todays_status(self):
        sched = await self._weekday_schedule()
        st = await self._structure()
        Contract = get_model("Contract")
        Employee = get_model("Employee")
        _, anchor = await self._running_contract(sched, st)
        company = anchor.company_id

        # Left on 20 January; the contract has expired since.
        leaver = await Employee.create(name=f"Leaver {uuid.uuid4().hex[:4]}")
        ended = await Contract.create(employee=leaver.id, date_start=date(2023, 1, 1), date_end=date(2024, 1, 20),
                                      wage=5000, work_schedule=sched.id, salary_structure=st.id)
        await Contract.action_run([await Contract.filter(id=ended.id).first()])
        await Contract.action_expire([await Contract.filter(id=ended.id).first()])

        # Running now, but only from March: nothing to pay for January.
        joiner = await Employee.create(name=f"Joiner {uuid.uuid4().hex[:4]}")
        later = await Contract.create(employee=joiner.id, date_start=date(2024, 3, 1),
                                      wage=5000, work_schedule=sched.id, salary_structure=st.id)
        await Contract.action_run([await Contract.filter(id=later.id).first()])

        # Changed contract mid-month: one payslip, on the newer contract.
        mover = await Employee.create(name=f"Mover {uuid.uuid4().hex[:4]}")
        old = await Contract.create(employee=mover.id, date_start=date(2023, 1, 1), date_end=date(2024, 1, 14),
                                    wage=5000, work_schedule=sched.id, salary_structure=st.id)
        await Contract.action_run([await Contract.filter(id=old.id).first()])
        new = await Contract.create(employee=mover.id, date_start=date(2024, 1, 15),
                                    wage=6000, work_schedule=sched.id, salary_structure=st.id)
        await Contract.action_run([await Contract.filter(id=new.id).first()])

        paid = await self._run(company, employees=[["link", [leaver.id, joiner.id, mover.id]]])
        self.assertEqual(paid, {leaver.id, mover.id})
        slips = await get_model("Payslip").filter(employee=mover.id).all()
        self.assertEqual([s.contract_id for s in slips], [new.id])

    async def test_generate_twice_adds_no_second_payslip(self):
        sched = await self._weekday_schedule()
        st = await self._structure()
        emp, contract = await self._running_contract(sched, st)
        Run = get_model("PayslipRun")
        run = await Run.create(name="Jan", date_from=JAN_FROM, date_to=JAN_TO, company=contract.company_id,
                               employees=[["link", [emp.id]]])
        await Run.action_generate([await Run.filter(id=run.id).first()])
        await Run.action_generate([await Run.filter(id=run.id).first()])
        self.assertEqual(await get_model("Payslip").filter(run=run.id).count(), 1)
