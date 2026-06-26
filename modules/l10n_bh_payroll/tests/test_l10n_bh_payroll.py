import uuid
from datetime import date
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestBahrainPayroll(TestCase):
    async def test_leaving_indemnity(self):
        eosb = await get_model("SalaryStructure").filter(name="Bahrain End-of-Service (Leaving Indemnity)").first()
        self.assertIsNotNone(eosb)
        WS = get_model("WorkSchedule"); WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for d in ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday"]:
            await WSL.create(schedule=sched.id, day_of_week=d, start_time=8.0, end_time=16.0)
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", hire_date=date(2018, 1, 1))  # ~6 years
        Contract = get_model("Contract")
        c = await Contract.create(employee=emp.id, date_start=date(2018, 1, 1), wage=10000,
                                  work_schedule=sched.id, salary_structure=eosb.id)
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=c.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 1),
                              settlement_type="Termination", salary_structure=eosb.id)
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        # (3×15 + 3×30) days × (10000/30) ≈ 45000.
        self.assertTrue(44000 < next(l.amount for l in fresh.lines if l.code == "eosb") < 46000)
