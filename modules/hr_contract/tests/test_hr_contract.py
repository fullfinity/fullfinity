import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError


class ContractBase(TestCase):
    async def _emp(self, name="Emp"):
        return await get_model("Employee").create(name=f"{name} {uuid.uuid4().hex[:4]}")

    async def _schedule(self):
        return await get_model("WorkSchedule").create(name=f"Sched {uuid.uuid4().hex[:4]}")

    async def _contract(self, emp, **vals):
        return await get_model("Contract").create(employee=emp.id, date_start=date(2024, 1, 1), **vals)


class TestContract(ContractBase):
    async def test_create_assigns_ref(self):
        c = await self._contract(await self._emp())
        self.assertTrue(c.contract_ref.startswith("CON/"), c.contract_ref)

    async def test_run_syncs_employee_fields(self):
        emp = await self._emp()
        sched = await self._schedule()
        pos = await get_model("JobPosition").create(name=f"Eng {uuid.uuid4().hex[:4]}")
        dept = await get_model("Department").create(name=f"Eng {uuid.uuid4().hex[:4]}")
        C = get_model("Contract")
        c = await self._contract(emp, work_schedule=sched.id, job_position=pos.id, department=dept.id, wage=5000)
        await C.action_run([await C.filter(id=c.id).first()])
        self.assertEqual((await C.filter(id=c.id).first()).state, "Running")
        fresh_emp = await get_model("Employee").filter(id=emp.id).first()
        self.assertEqual(fresh_emp.work_schedule_id, sched.id)
        self.assertEqual(fresh_emp.job_position_id, pos.id)
        self.assertEqual(fresh_emp.department_id, dept.id)

    async def test_new_running_supersedes_previous(self):
        emp = await self._emp()
        s1 = await self._schedule()
        s2 = await self._schedule()
        C = get_model("Contract")
        c1 = await self._contract(emp, work_schedule=s1.id)
        await C.action_run([await C.filter(id=c1.id).first()])
        c2 = await self._contract(emp, work_schedule=s2.id)
        await C.action_run([await C.filter(id=c2.id).first()])
        self.assertEqual((await C.filter(id=c1.id).first()).state, "Expired")
        self.assertEqual((await C.filter(id=c2.id).first()).state, "Running")
        self.assertEqual((await get_model("Employee").filter(id=emp.id).first()).work_schedule_id, s2.id)

    async def test_salary_structure_components(self):
        S = get_model("SalaryStructure")
        Comp = get_model("SalaryComponent")
        st = await S.create(name=f"Standard {uuid.uuid4().hex[:4]}")
        await Comp.create(structure=st.id, name="Basic", code="basic", component_type="Base", default_amount=3000)
        await Comp.create(structure=st.id, name="Housing", code="housing", component_type="Allowance", default_amount=1000)
        fresh = await S.filter(id=st.id).first()
        await fresh.fetch_related("components")
        self.assertEqual(len(fresh.components), 2)
        self.assertEqual({c.code for c in fresh.components}, {"basic", "housing"})
