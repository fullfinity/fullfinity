# SPDX-License-Identifier: Apache-2.0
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
        self.assertTrue(emp.employee_ref.startswith("EMP-"), emp.employee_ref)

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

    async def test_timezone_seeded_from_user_on_link(self):
        """Linking an employee to a user seeds the employee's timezone from that user."""
        Employee = get_model("Employee")
        user = (await get_model("User").create(
            name=f"TZ User {uuid.uuid4().hex[:4]}", email=f"tz{uuid.uuid4().hex[:6]}@x.io",
            timezone="Australia/Sydney",
        ))[0]
        # Seeded at create time when the user is given.
        emp = await self._employee(f"TZ Emp {uuid.uuid4().hex[:4]}", user=user.id)
        emp = await Employee.filter(id=emp.id).first()
        self.assertEqual(emp.timezone, "Australia/Sydney")
        # An explicit timezone on the same create is respected (not overridden).
        emp2 = await self._employee(f"TZ Emp2 {uuid.uuid4().hex[:4]}", user=user.id, timezone="UTC")
        emp2 = await Employee.filter(id=emp2.id).first()
        self.assertEqual(emp2.timezone, "UTC")

    async def test_timezone_defaults_utc_without_user(self):
        emp = await self._employee(f"No User {uuid.uuid4().hex[:4]}")
        emp = await get_model("Employee").filter(id=emp.id).first()
        self.assertEqual(emp.timezone, "UTC")

    async def test_user_timezone_change_propagates_to_all_linked_employees(self):
        """A user timezone change flows to every employee linked to that user (a single
        login can back an employee per company)."""
        Employee = get_model("Employee")
        user = (await get_model("User").create(
            name=f"Multi {uuid.uuid4().hex[:4]}", email=f"m{uuid.uuid4().hex[:6]}@x.io",
            timezone="UTC",
        ))[0]
        e1 = await self._employee(f"E1 {uuid.uuid4().hex[:4]}", user=user.id)
        e2 = await self._employee(f"E2 {uuid.uuid4().hex[:4]}", user=user.id)
        await user.update(timezone="America/New York")
        e1 = await Employee.filter(id=e1.id).first()
        e2 = await Employee.filter(id=e2.id).first()
        self.assertEqual(e1.timezone, "America/New York")
        self.assertEqual(e2.timezone, "America/New York")

    async def test_a_device_reported_zone_does_not_move_the_employee(self):
        """A zone the user's DEVICE reported is where they happen to be (a business trip);
        the employee's zone drives their schedule and attendance, so only a zone the person
        chose may move it."""
        Employee = get_model("Employee")
        user = (await get_model("User").create(
            name=f"Traveller {uuid.uuid4().hex[:4]}", email=f"t{uuid.uuid4().hex[:6]}@x.io",
        ))[0]
        self.assertTrue(user.timezone_auto)
        emp = await self._employee(f"Trav {uuid.uuid4().hex[:4]}", user=user.id)

        self.assertTrue(await user.adopt_device_timezone("Asia/Singapore"))
        self.assertEqual((await Employee.filter(id=emp.id).first()).timezone, "UTC")


class TestDepartment(HrTestBase):
    async def test_complete_name_is_parent_qualified(self):
        parent = await self._department("Sales")
        child = await self._department("EMEA", parent=parent.id)
        await child.fetch_related("parent")
        self.assertEqual(child.complete_name, "Sales / EMEA")

    async def test_reparent_propagates_complete_name_to_descendants(self):
        """Reparenting a node in a self-referential tree must repropagate the derived
        `complete_name` (which depends on `parent__complete_name`) to every descendant.
        Regression guard: the inverse-dependency query for a self-referential path joins
        the same table twice, which must be uniquely aliased (else DuplicateAliasError).
        """
        Department = get_model("Department")
        root = await self._department("Root")
        mid = await self._department("Mid", parent=root.id)
        leaf = await self._department("Leaf", parent=mid.id)
        self.assertEqual((await Department.filter(id=leaf.id).first()).complete_name, "Root / Mid / Leaf")

        # Reparent `mid` under a different root — the cascade must reach `leaf`.
        other = await self._department("Other")
        await mid.update(parent=other.id)
        self.assertEqual((await Department.filter(id=mid.id).first()).complete_name, "Other / Mid")
        self.assertEqual((await Department.filter(id=leaf.id).first()).complete_name, "Other / Mid / Leaf")

    async def test_member_count(self):
        dept = await self._department(f"Eng {uuid.uuid4().hex[:4]}")
        await self._employee("Dev 1", department=dept.id)
        await self._employee("Dev 2", department=dept.id)
        fresh = await get_model("Department").filter(id=dept.id).first()
        # No compute to invoke: `member_count` is an `aggregate=Count("employees")`, so
        # reading the record IS the query. Calling a compute by hand was the old shape.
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


class TestEmployeePrivateFieldAccess(TestCase):
    """Private employee fields (bank/national id/DOB/personal + emergency contacts)
    are withheld from serialize() for anyone outside hr_manager — the DATA layer,
    not just the form. Employee is a company-wide directory, so this is what keeps a
    colleague from pulling another's sensitive data via a plain query."""

    from contextlib import asynccontextmanager as _acm

    PRIVATE = [
        "date_of_birth", "personal_email", "personal_phone",
        "emergency_contact_name", "emergency_contact_phone",
        "national_id", "nationality", "bank_account",
    ]
    PUBLIC = ["name", "work_email", "department", "job_position"]

    async def _user_in(self, group_identifier, email):
        User = get_model("User")
        Group = get_model("Group")
        Company = get_model("Company")
        company = await Company.filter().first()
        user = await User.create(
            name=group_identifier, email=email, state="Activated", default_company=company
        )
        group = await Group.filter(identifier__eq=group_identifier).first()
        await user.update(groups=[["link", group.id]])
        return user

    @_acm
    async def _as(self, user):
        from fullfinity.engine.context import elevate_ctx
        env = type(self).env
        ou, oid, ocids = env._user, env.user_id, env.active_company_ids
        env.user = user
        cid = env.default_company_id
        env.active_company_ids = [cid] if cid else []
        await env.build_caches(only_user_registry=True)
        token = elevate_ctx.set(False)
        try:
            yield
        finally:
            elevate_ctx.reset(token)
            env._user, env.user_id, env.active_company_ids = ou, oid, ocids

    async def _make_employee(self):
        Country = get_model("Country")
        country = await Country.filter().first()
        return await get_model("Employee").create(
            name=f"Sensitive {uuid.uuid4().hex[:4]}",
            work_email="work@co.test",
            national_id="NAT-999",
            bank_account="ACC-123456",
            personal_email="private@home.test",
            nationality=country.id if country else None,
        )

    async def test_plain_employee_cannot_read_private_fields(self):
        from fullfinity.engine.utils import serialize
        emp = await self._make_employee()
        user = await self._user_in("hr_user", f"u-{uuid.uuid4().hex[:6]}@x.com")
        async with self._as(user):
            fresh = await get_model("Employee").filter(id=emp.id).first()
            data = await serialize(fresh)
        for f in self.PRIVATE:
            self.assertNotIn(f, data, f"{f} must be withheld from a non-HR user")
        for f in self.PUBLIC:
            self.assertIn(f, data, f"{f} is directory data and should be visible")

    async def test_hr_manager_can_read_private_fields(self):
        from fullfinity.engine.utils import serialize
        emp = await self._make_employee()
        user = await self._user_in("hr_manager", f"m-{uuid.uuid4().hex[:6]}@x.com")
        async with self._as(user):
            fresh = await get_model("Employee").filter(id=emp.id).first()
            data = await serialize(fresh)
        self.assertEqual(data.get("bank_account"), "ACC-123456")
        self.assertEqual(data.get("national_id"), "NAT-999")


class TestEmployeeOrgReportsSearch(TestCase):
    """Employee.name_search scopes to the current user's org subtree ONLY when the
    caller sends ctx {scope: org_reports} (the leave picker). HR/admin see everyone;
    an unrelated search context is unaffected."""

    from contextlib import asynccontextmanager as _acm

    async def _user_in(self, group_identifier, email):
        User = get_model("User")
        Group = get_model("Group")
        Company = get_model("Company")
        company = await Company.filter().first()
        user = await User.create(
            name=group_identifier, email=email, state="Activated", default_company=company
        )
        group = await Group.filter(identifier__eq=group_identifier).first()
        await user.update(groups=[["link", group.id]])
        return user

    @_acm
    async def _as(self, user):
        from fullfinity.engine.context import elevate_ctx
        env = type(self).env
        ou, oid, ocids = env._user, env.user_id, env.active_company_ids
        env.user = user
        cid = env.default_company_id
        env.active_company_ids = [cid] if cid else []
        await env.build_caches(only_user_registry=True)
        token = elevate_ctx.set(False)
        try:
            yield
        finally:
            elevate_ctx.reset(token)
            env._user, env.user_id, env.active_company_ids = ou, oid, ocids

    @_acm
    async def _scope(self, scope):
        from fullfinity.engine.context import name_search_ctx
        token = name_search_ctx.set({"scope": scope} if scope else {})
        try:
            yield
        finally:
            name_search_ctx.reset(token)

    async def _tree(self):
        Employee = get_model("Employee")
        boss_user = await self._user_in("hr_user", f"boss-{uuid.uuid4().hex[:6]}@x.com")
        boss = (await Employee.create(name=f"Boss {uuid.uuid4().hex[:4]}", user=boss_user.id))[0]
        mid = (await Employee.create(name=f"Mid {uuid.uuid4().hex[:4]}", manager=boss.id))[0]
        deep = (await Employee.create(name=f"Deep {uuid.uuid4().hex[:4]}", manager=mid.id))[0]
        outsider = (await Employee.create(name=f"Out {uuid.uuid4().hex[:4]}"))[0]
        return boss_user, boss, mid, deep, outsider

    async def test_regular_user_sees_only_their_subtree(self):
        Employee = get_model("Employee")
        boss_user, boss, mid, deep, outsider = await self._tree()
        async with self._as(boss_user), self._scope("org_reports"):
            found = {e.id for e in await Employee.name_search(term=None, limit=100)}
        self.assertEqual(found, {boss.id, mid.id, deep.id})  # subtree incl. indirect
        self.assertNotIn(outsider.id, found)

    async def test_without_scope_ctx_all_employees_visible(self):
        Employee = get_model("Employee")
        boss_user, boss, mid, deep, outsider = await self._tree()
        async with self._as(boss_user), self._scope(None):
            found = {e.id for e in await Employee.name_search(term=None, limit=100)}
        self.assertIn(outsider.id, found)  # a normal picker is not scoped

    async def test_hr_manager_sees_everyone_even_with_scope(self):
        Employee = get_model("Employee")
        _bu, boss, mid, deep, outsider = await self._tree()
        hr = await self._user_in("hr_manager", f"hr-{uuid.uuid4().hex[:6]}@x.com")
        async with self._as(hr), self._scope("org_reports"):
            found = {e.id for e in await Employee.name_search(term=None, limit=100)}
        self.assertIn(outsider.id, found)
