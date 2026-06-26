import uuid
from datetime import date
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestGBPayroll(TestCase):
    async def test_structure_computes_with_tax(self):
        st = await get_model("SalaryStructure").filter(name="United Kingdom Standard").first()
        self.assertIsNotNone(st)
        WS = get_model("WorkSchedule"); WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for d in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=d, start_time=9.0, end_time=17.0)
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}")
        Contract = get_model("Contract")
        c = await Contract.create(employee=emp.id, date_start=date(2023, 1, 1), wage=5000,
                                  work_schedule=sched.id, salary_structure=st.id)
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=c.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 31))
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.gross, float(5000))          # full wage at full attendance
        self.assertGreater(fresh.total_deductions, 0.0)        # income tax (and contributions) applied
        self.assertEqual(round(fresh.net, 2), round(fresh.gross - fresh.total_deductions, 2))
        self.assertLess(fresh.net, fresh.gross)

    async def test_redundancy(self):
        sev = await get_model("SalaryStructure").filter(name="UK Statutory Redundancy (Simplified)").first()
        self.assertIsNotNone(sev)
        WS = get_model("WorkSchedule"); WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for d in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=d, start_time=9.0, end_time=17.0)
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", hire_date=date(2018, 1, 1))
        Contract = get_model("Contract")
        c = await Contract.create(employee=emp.id, date_start=date(2018, 1, 1), wage=4000, work_schedule=sched.id, salary_structure=sev.id)
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=c.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 1),
                              settlement_type="Termination", salary_structure=sev.id)
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        # ~6 weeks × capped weekly pay (£700, since 4000×12/52 > 700) ≈ 4200.
        self.assertTrue(4000 < next(l.amount for l in fresh.lines if l.code == "redundancy") < 4300)
