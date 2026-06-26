import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError


class HrTestBase(TestCase):
    async def _employee(self, name, **vals):
        return await get_model("Employee").create(name=name, **vals)

    async def _department(self, name, **vals):
        return await get_model("Department").create(name=name, **vals)


class TestEmployee(HrTestBase):
    async def test_employee_ref_auto_assigned(self):
        """create() auto-assigns a sequence-based reference."""
        emp = await self._employee(f"Alice {uuid.uuid4().hex[:4]}")
        self.assertTrue(emp.employee_ref, "employee_ref should be auto-assigned")
        self.assertTrue(emp.employee_ref.startswith("EMP/"), emp.employee_ref)

    async def test_employee_ref_respected_when_given(self):
        ref = f"CUSTOM/{uuid.uuid4().hex[:5]}"
        emp = await self._employee(f"Bob {uuid.uuid4().hex[:4]}", employee_ref=ref)
        self.assertEqual(emp.employee_ref, ref)

    async def test_manager_hierarchy_and_cycle_guard(self):
        """_parent_field on `manager` maintains the chain, and the cycle guard now
        fires through the real update() chokepoint — on instance update(), bulk
        update([...]), and QuerySet.update() — not only via the direct helper."""
        Employee = get_model("Employee")
        boss = await self._employee("Boss")
        report = await self._employee("Report", manager=boss.id)
        await report.fetch_related("manager")
        self.assertEqual(report.manager.id, boss.id)

        # A valid reparent through update() still succeeds.
        grand = await self._employee("Grand")
        await boss.update(manager=grand.id)
        fresh_boss = await Employee.filter(id=boss.id).first()
        self.assertEqual(fresh_boss.manager_id, grand.id)

        # Making boss report to its own report is a cycle. Every update path must
        # reject it (previously these silently skipped constraint validation).
        # 1) instance update()
        boss_rec = await Employee.filter(id=boss.id).first()
        with self.assertRaises(FullfinityError):
            await boss_rec.update(manager=report.id)
        # 2) bulk classmethod update([...])
        boss_rec = await Employee.filter(id=boss.id).first()
        with self.assertRaises(FullfinityError):
            await Employee.update([boss_rec], manager=report.id)
        # 3) QuerySet.update()
        with self.assertRaises(FullfinityError):
            await Employee.filter(id=boss.id).update(manager=report.id)

        # The guard rejected before writing — boss still reports to grand.
        unchanged = await Employee.filter(id=boss.id).first()
        self.assertEqual(unchanged.manager_id, grand.id)

    async def test_unconstrained_update_is_unaffected(self):
        """Updating a field no constraint depends on runs the inert fast path —
        the record updates normally and nothing rejects it."""
        emp = await self._employee("Renamer")
        await emp.update(name="Renamed")
        fresh = await get_model("Employee").filter(id=emp.id).first()
        self.assertEqual(fresh.name, "Renamed")


class TestDepartment(HrTestBase):
    async def test_complete_name_is_parent_qualified(self):
        parent = await self._department("Sales")
        child = await self._department("EMEA", parent=parent.id)
        await child.fetch_related("parent")
        self.assertEqual(child.complete_name, "Sales / EMEA")

    async def test_member_count(self):
        dept = await self._department(f"Eng {uuid.uuid4().hex[:4]}")
        await self._employee("Dev 1", department=dept.id)
        await self._employee("Dev 2", department=dept.id)
        fresh = await get_model("Department").filter(id=dept.id).first()
        await fresh.compute_member_count()
        self.assertEqual(fresh.member_count, 2)


class TestSkills(HrTestBase):
    async def test_employee_skill(self):
        emp = await self._employee("Skilled")
        stype = await get_model("SkillType").create(name=f"Lang {uuid.uuid4().hex[:4]}")
        level = await get_model("SkillLevel").create(name="Fluent", skill_type=stype.id, level_progress=80)
        skill = await get_model("EmployeeSkill").create(
            employee=emp.id, skill_type=stype.id, skill_level=level.id
        )
        await emp.fetch_related("skills")
        self.assertEqual(len(emp.skills), 1)
        self.assertEqual(emp.skills[0].id, skill.id)
