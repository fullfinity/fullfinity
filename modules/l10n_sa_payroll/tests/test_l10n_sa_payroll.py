import uuid
from datetime import date
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestSaudiPayroll(TestCase):
    async def _schedule(self):
        WS = get_model("WorkSchedule"); WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for d in ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday"]:
            await WSL.create(schedule=sched.id, day_of_week=d, start_time=8.0, end_time=16.0)
        return sched

    async def _emp_contract(self, structure, wage=10000, hire=date(2023, 1, 1), nationality=None):
        sched = await self._schedule()
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", hire_date=hire, nationality=nationality)
        Contract = get_model("Contract")
        c = await Contract.create(employee=emp.id, date_start=hire, wage=wage,
                                  work_schedule=sched.id, salary_structure=structure.id)
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        return emp, await Contract.filter(id=c.id).first()

    async def test_gosi_national_vs_expat(self):
        st = await get_model("SalaryStructure").filter(name="Saudi Standard").first()
        self.assertIsNotNone(st)
        ksa = await get_model("Country").create(name=f"KSA {uuid.uuid4().hex[:4]}")
        P = get_model("Payslip")
        # National: company country == nationality → GOSI employee 9.75% of (basic+housing).
        nat_emp, nat_c = await self._emp_contract(st, nationality=ksa.id)
        company = await get_model("Company").filter(id=nat_c.company_id).first()
        await get_model("Company").update([company], country=ksa.id)
        nat = await P.create(employee=nat_emp.id, contract=nat_c.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 31))
        await P.action_compute([await P.filter(id=nat.id).first()])
        nat = await P.filter(id=nat.id).first()
        # basic 6000 + housing 2500 = 8500; employee 9.75% = 828.75; employer 11.75% = 998.75.
        self.assertEqual(nat.total_deductions, 828.75)
        self.assertEqual(nat.employer_cost, 998.75)
        # Expat: no nationality match → no employee GOSI, employer only 2% hazard = 170.
        exp_emp, exp_c = await self._emp_contract(st)  # no nationality
        exp = await P.create(employee=exp_emp.id, contract=exp_c.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 31))
        await P.action_compute([await P.filter(id=exp.id).first()])
        exp = await P.filter(id=exp.id).first()
        self.assertEqual(exp.total_deductions, 0.0)
        self.assertEqual(exp.employer_cost, 170.0)

    async def test_end_of_service_award(self):
        eosb = await get_model("SalaryStructure").filter(name="Saudi End-of-Service Award").first()
        self.assertIsNotNone(eosb)
        emp, c = await self._emp_contract(eosb, wage=10000, hire=date(2018, 1, 1))  # ~6 years
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=c.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 1),
                              settlement_type="Termination", salary_structure=eosb.id)
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        # (5×0.5 + 1×1.0) months × 10000 ≈ 35000.
        self.assertTrue(34000 < next(l.amount for l in fresh.lines if l.code == "eosb") < 36000)
