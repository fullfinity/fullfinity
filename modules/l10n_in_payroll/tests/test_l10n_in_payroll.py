import uuid
from datetime import date
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestIndiaPayroll(TestCase):
    async def test_basic_pf_and_tds(self):
        st = await get_model("SalaryStructure").filter(name="India Standard").first()
        self.assertIsNotNone(st)
        WS = get_model("WorkSchedule"); WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for d in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=d, start_time=9.0, end_time=17.0)
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}")
        Contract = get_model("Contract")
        c = await Contract.create(employee=emp.id, date_start=date(2023, 1, 1), wage=100000,
                                  work_schedule=sched.id, salary_structure=st.id)
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=c.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 31))
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        # Basic 50000 → PF = 15000*12% = 1800. Annual 12L → TDS 90000/12 = 7500.
        self.assertEqual(fresh.gross, 100000.0)
        self.assertEqual(fresh.total_deductions, 9300.0)  # 1800 + 7500
        self.assertEqual(fresh.net, 90700.0)

    async def _grat_contract(self, hire, wage=100000):
        WS = get_model("WorkSchedule"); WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for d in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=d, start_time=9.0, end_time=17.0)
        grat = await get_model("SalaryStructure").filter(name="India Gratuity").first()
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", hire_date=hire)
        Contract = get_model("Contract")
        c = await Contract.create(employee=emp.id, date_start=hire, wage=wage,
                                  work_schedule=sched.id, salary_structure=grat.id)
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        return emp, await Contract.filter(id=c.id).first(), grat

    async def _gratuity(self, hire):
        emp, c, grat = await self._grat_contract(hire)
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=c.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 1),
                              settlement_type="Termination", salary_structure=grat.id)
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        return next(l.amount for l in fresh.lines if l.code == "gratuity")

    async def test_gratuity_cliff_under_five_years(self):
        self.assertEqual(await self._gratuity(date(2022, 1, 1)), 0.0)  # ~2 yrs → not eligible

    async def test_gratuity_after_five_years(self):
        # ~6 yrs × 15 days × (basic 50000 / 26) ≈ 173k.
        self.assertTrue(165000 < await self._gratuity(date(2018, 1, 1)) < 180000)
