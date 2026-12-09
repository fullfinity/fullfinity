# SPDX-License-Identifier: Apache-2.0
"""Recovering employee advances from pay: the instalments add up to exactly the advance, a
locked payslip records its deduction once, net pay and the per-payslip cap are never exceeded
(what they cut back carries over), and a final settlement takes whatever is still owed.

Run: ./fullfinity-server -c config.yaml test --module hr_advance_payroll
"""
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


def _month(year, month):
    start = date(year, month, 1)
    end = (date(year + month // 12, month % 12 + 1, 1) - start)
    return start, date(year, month, end.days)


class AdvancePayrollBase(TestCase):
    async def _schedule(self):
        WS = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
        return sched

    async def _structure(self, pension=0.0, **vals):
        S = get_model("SalaryStructure")
        C = get_model("SalaryComponent")
        st = await S.create(name=f"Std {uuid.uuid4().hex[:4]}", verified=True, **vals)
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage * paid_days / working_days", sequence=10)
        if pension:
            await C.create(structure=st.id, name="Pension", code="pension", component_type="Deduction",
                           amount_type="Percentage", rate=pension, base_code="basic", sequence=30)
        return st

    async def _employee(self, wage=9000.0, structure=None):
        structure = structure or await self._structure()
        emp = await get_model("Employee").create(name=f"Emp {uuid.uuid4().hex[:4]}", hire_date=date(2020, 1, 1))
        Contract = get_model("Contract")
        c = await Contract.create(
            employee=emp.id, date_start=date(2020, 1, 1), wage=wage,
            work_schedule=(await self._schedule()).id, salary_structure=structure.id,
        )
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        return emp, await Contract.filter(id=c.id).first()

    async def _loan(self, emp, amount, start, count=None, each=None, kind="Loan"):
        """An open loan recovered from pay — opened as an opening balance, which pays nothing
        out, so these tests need no bank."""
        Advance = get_model("EmployeeAdvance")
        vals = {"instalment_basis": "Fixed Amount", "instalment_amount": each} if each else \
            {"instalment_basis": "Number of Instalments", "instalment_count": count or 1}
        advance = await Advance.create(
            kind=kind, employee=emp.id, amount=amount, date=date(2023, 12, 31),
            is_opening_balance=True, recovery_method="Payroll Deduction", recovery_start=start, **vals,
        )
        await Advance.action_record_opening_balance([await Advance.filter(id=advance.id).first()])
        return await Advance.filter(id=advance.id).first()

    async def _slip(self, emp, contract, year, month, settlement_type="Regular", lock=True):
        P = get_model("Payslip")
        d_from, d_to = _month(year, month)
        slip = await P.create(employee=emp.id, contract=contract.id, date_from=d_from, date_to=d_to,
                              settlement_type=settlement_type)
        await P.action_compute([await P.filter(id=slip.id).first()])
        if lock:
            await P.action_lock([await P.filter(id=slip.id).first()])
        return await P.filter(id=slip.id).first()

    async def _recovered(self, slip):
        lines = await get_model("PayslipLine").filter(payslip=slip.id, code="advance_recovery").all()
        return round(sum(l.amount for l in lines), 2)

    async def _owed(self, advance):
        return await (await get_model("EmployeeAdvance").filter(id=advance.id).first()).balance()


class TestInstalmentSchedule(AdvancePayrollBase):
    async def test_a_number_of_instalments_recovers_the_exact_total(self):
        emp, _contract = await self._employee()
        advance = await self._loan(emp, 1000.0, date(2024, 1, 1), count=3)
        await advance.fetch_related("currency")
        schedule = advance.instalment_schedule(1000.0)
        self.assertEqual(schedule, [333.33, 333.33, 333.34])
        self.assertEqual(round(sum(schedule), 2), 1000.0)

    async def test_a_fixed_amount_recovers_the_exact_total(self):
        emp, _contract = await self._employee()
        advance = await self._loan(emp, 1000.0, date(2024, 1, 1), each=400.0)
        await advance.fetch_related("currency")
        self.assertEqual(advance.instalment_schedule(1000.0), [400.0, 400.0, 200.0])

    async def test_payslips_recover_it_to_the_cent(self):
        emp, contract = await self._employee()
        advance = await self._loan(emp, 1000.0, date(2024, 1, 1), count=3)
        taken = [await self._recovered(await self._slip(emp, contract, 2024, m)) for m in (1, 2, 3, 4)]
        self.assertEqual(taken, [333.33, 333.33, 333.34, 0.0])
        self.assertEqual(await self._owed(advance), 0.0)
        self.assertEqual((await get_model("EmployeeAdvance").filter(id=advance.id).first()).state, "Settled")


class TestLockRecordsOnce(AdvancePayrollBase):
    async def test_lock_records_the_deduction_once_and_cancel_removes_it(self):
        P = get_model("Payslip")
        Movement = get_model("AdvanceMovement")
        emp, contract = await self._employee()
        advance = await self._loan(emp, 3000.0, date(2024, 1, 1), count=3)

        slip = await self._slip(emp, contract, 2024, 1, lock=False)
        self.assertEqual(await self._recovered(slip), 1000.0)
        self.assertEqual(await self._owed(advance), 3000.0)   # computed is not recorded yet
        await P.action_lock([slip])
        slip = await P.filter(id=slip.id).first()
        self.assertEqual(await self._owed(advance), 2000.0)
        # Locking again records nothing twice.
        await P._reconcile_on_lock(slip)
        moves = await Movement.filter(payslip=slip.id).all()
        self.assertEqual([(m.kind, m.amount) for m in moves], [("Payroll Deduction", -1000.0)])

        await P.action_cancel([slip])
        self.assertEqual(await self._owed(advance), 3000.0)
        self.assertEqual(await Movement.filter(payslip=slip.id).count(), 0)

        # Corrected and locked again: recorded again, once.
        await P.action_reset_to_draft([await P.filter(id=slip.id).first()])
        await P.action_compute([await P.filter(id=slip.id).first()])
        await P.action_lock([await P.filter(id=slip.id).first()])
        self.assertEqual(await self._owed(advance), 2000.0)
        self.assertEqual(await Movement.filter(payslip=slip.id).count(), 1)

    async def test_a_computed_payslip_is_not_taken_twice(self):
        emp, contract = await self._employee()
        await self._loan(emp, 1000.0, date(2024, 1, 1), count=1)
        first = await self._slip(emp, contract, 2024, 1, lock=False)
        self.assertEqual(await self._recovered(first), 1000.0)
        # Another payslip computed while the first is pending takes nothing more.
        second = await self._slip(emp, contract, 2024, 2, lock=False)
        self.assertEqual(await self._recovered(second), 0.0)

    async def test_nothing_is_recovered_before_the_first_month(self):
        emp, contract = await self._employee()
        advance = await self._loan(emp, 2000.0, date(2024, 3, 15), count=2)
        self.assertEqual(await self._recovered(await self._slip(emp, contract, 2024, 2)), 0.0)
        self.assertEqual(await self._recovered(await self._slip(emp, contract, 2024, 3)), 1000.0)
        self.assertEqual(await self._owed(advance), 1000.0)

    async def test_an_opening_balance_pays_nothing_out(self):
        emp, _contract = await self._employee()
        advance = await self._loan(emp, 2000.0, date(2024, 3, 1), count=2)
        self.assertIsNone(advance.disbursement_payment_id)
        self.assertEqual(await get_model("Payment").filter(memo__icontains=advance.reference).count(), 0)


class TestCaps(AdvancePayrollBase):
    async def test_never_beyond_net_pay_and_the_rest_carries_over(self):
        # Wage 1000, pension 10% → net 900. A 1500 instalment takes 900; the 600 left over
        # is taken the next month along with that month's own instalment.
        emp, contract = await self._employee(wage=1000.0, structure=await self._structure(pension=10.0))
        advance = await self._loan(emp, 3000.0, date(2024, 1, 1), each=1500.0)
        jan = await self._slip(emp, contract, 2024, 1)
        self.assertEqual(await self._recovered(jan), 900.0)
        self.assertEqual(jan.net, 0.0)
        self.assertEqual(await self._recovered(await self._slip(emp, contract, 2024, 2)), 900.0)
        self.assertEqual(await self._owed(advance), 1200.0)   # nothing was dropped

    async def test_a_company_cap_cuts_the_instalment_and_carries_the_rest(self):
        CompanyConfig = get_model("CompanyConfig")
        emp, contract = await self._employee(wage=9000.0)
        await CompanyConfig.set_value("hr_advance_recovery_cap", 10.0, contract.company_id)
        try:
            advance = await self._loan(emp, 2000.0, date(2024, 1, 1), count=2)
            taken = [await self._recovered(await self._slip(emp, contract, 2024, m)) for m in (1, 2, 3)]
            self.assertEqual(taken, [900.0, 900.0, 200.0])
            self.assertEqual(await self._owed(advance), 0.0)
        finally:
            await CompanyConfig.set_value("hr_advance_recovery_cap", None, contract.company_id)

    async def test_the_structures_legal_limit_applies_when_the_company_sets_none(self):
        emp, contract = await self._employee(wage=5000.0, structure=await self._structure(loan_recovery_cap=10.0))
        await self._loan(emp, 2000.0, date(2024, 1, 1), count=1)
        self.assertEqual(await self._recovered(await self._slip(emp, contract, 2024, 1)), 500.0)


class TestFinalSettlement(AdvancePayrollBase):
    async def test_final_settlement_takes_what_is_owed(self):
        emp, contract = await self._employee(wage=9000.0)
        advance = await self._loan(emp, 6000.0, date(2024, 1, 1), count=12)
        await self._slip(emp, contract, 2024, 1)
        final = await self._slip(emp, contract, 2024, 2, settlement_type="Termination")
        self.assertEqual(await self._recovered(final), 5500.0)
        self.assertEqual(await self._owed(advance), 0.0)

    async def test_a_shortfall_stays_outstanding(self):
        emp, contract = await self._employee(wage=2000.0)
        advance = await self._loan(emp, 6000.0, date(2024, 1, 1), count=12)
        final = await self._slip(emp, contract, 2024, 1, settlement_type="Termination")
        self.assertEqual(await self._recovered(final), 2000.0)
        self.assertEqual(final.net, 0.0)
        self.assertEqual(await self._owed(advance), 4000.0)
        self.assertEqual((await get_model("EmployeeAdvance").filter(id=advance.id).first()).state, "Open")


class TestCashAdvanceRemainder(AdvancePayrollBase):
    async def test_cash_advance_remainder_goes_to_the_next_payslip(self):
        Advance = get_model("EmployeeAdvance")
        emp, contract = await self._employee()
        advance = await Advance.create(
            kind="Cash Advance", employee=emp.id, amount=300.0, date=date(2023, 12, 31),
            is_opening_balance=True, recovery_method="Direct Repayment", due_date=date(2024, 1, 31),
        )
        await Advance.action_record_opening_balance([await Advance.filter(id=advance.id).first()])
        await Advance.action_deduct_from_pay([await Advance.filter(id=advance.id).first()])
        advance = await Advance.filter(id=advance.id).first()
        self.assertEqual(advance.recovery_method, "Payroll Deduction")
        start = advance.recovery_start
        slip = await self._slip(emp, contract, start.year, start.month)
        self.assertEqual(await self._recovered(slip), 300.0)
        self.assertEqual(await self._owed(advance), 0.0)
