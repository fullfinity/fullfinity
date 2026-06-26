import base64
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestUAEPayroll(TestCase):
    async def test_seeded_structure_pays_full_wage(self):
        st = await get_model("SalaryStructure").filter(name="UAE Standard").first()
        self.assertIsNotNone(st)
        await st.fetch_related("components")
        self.assertEqual({c.code for c in st.components}, {"basic", "housing", "transport"})

        WS = get_model("WorkSchedule"); WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}")
        Contract = get_model("Contract")
        c = await Contract.create(employee=emp.id, date_start=date(2023, 1, 1), wage=10000,
                                  work_schedule=sched.id, salary_structure=st.id)
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=c.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 31))
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        # 60% + 25% + 15% = 100% of wage, full attendance → net == wage.
        self.assertEqual(fresh.net, 10000.0)

    async def test_seeded_gratuity_structure(self):
        """The UAE gratuity settlement: 21 days' basic/yr for the first 5 years, 30/yr
        after, on a Termination payslip driven by years_of_service."""
        grat = await get_model("SalaryStructure").filter(name="UAE End-of-Service Gratuity").first()
        self.assertIsNotNone(grat, "seeded UAE gratuity structure should exist")
        WS = get_model("WorkSchedule"); WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", hire_date=date(2021, 1, 1))
        Contract = get_model("Contract")
        c = await Contract.create(employee=emp.id, date_start=date(2021, 1, 1), wage=10000,
                                  work_schedule=sched.id, salary_structure=grat.id)
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=c.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 1),
                              settlement_type="Termination", salary_structure=grat.id)
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        gratuity = next(l.amount for l in fresh.lines if l.code == "gratuity")
        # ~3 years (2021→2024), all under 5 → 3 × 21 × (10000×0.6/30) = 3 × 21 × 200 = ~12600.
        self.assertTrue(12000 < gratuity < 13200, gratuity)

    async def test_wps_sif_generation(self):
        st = await get_model("SalaryStructure").filter(name="UAE Standard").first()
        WS = get_model("WorkSchedule"); WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}",
                                                 wps_personal_id="P123", wps_routing_code="R456", iban="AE0001")
        Contract = get_model("Contract")
        c = await Contract.create(employee=emp.id, date_start=date(2023, 1, 1), wage=10000,
                                  work_schedule=sched.id, salary_structure=st.id)
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        Run = get_model("PayslipRun")
        run = await Run.create(name="Jan WPS", date_from=date(2024, 1, 1), date_to=date(2024, 1, 31), company=c.company_id)
        await Run.action_generate([await Run.filter(id=run.id).first()])
        await Run.action_compute([await Run.filter(id=run.id).first()])
        await Run.action_lock([await Run.filter(id=run.id).first()])
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("wps_employer_id", "EID999", c.company_id)
        await CompanyConfig.set_value("wps_bank_routing", "BANK1", c.company_id)
        result = await Run.action_generate_wps([await Run.filter(id=run.id).first()])
        self.assertEqual(result["type"], "file_download")
        self.assertTrue(result["filename"].endswith(".sif"))
        text = base64.b64decode(result["content"]).decode("utf-8")
        # SCR header carries the employer identifiers; EDR carries the employee's bank details.
        self.assertIn("SCR,EID999,BANK1", text)
        self.assertIn("EDR,P123,R456,AE0001", text)
        self.assertIn("AED", text)
