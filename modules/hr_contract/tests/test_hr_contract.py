# SPDX-License-Identifier: Apache-2.0
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError, UserError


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
        self.assertTrue(c.contract_ref.startswith("CON-"), c.contract_ref)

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


class TestContractSalaryLines(ContractBase):
    async def _structure(self):
        S = get_model("SalaryStructure")
        Comp = get_model("SalaryComponent")
        st = await S.create(name=f"Standard {uuid.uuid4().hex[:4]}")
        await Comp.create(structure=st.id, name="Basic", code="basic", component_type="Base", default_amount=3000, sequence=10)
        await Comp.create(structure=st.id, name="Housing", code="housing", component_type="Allowance", default_amount=1000, sequence=20)
        return st

    async def test_structure_seeds_one_line_per_component(self):
        st = await self._structure()
        # Through the form's own path: the record as the browser posts it, then the effect.
        on_form = await get_model("Contract").new({"employee": (await self._emp()).id, "salary_structure": st.id}, False)
        on_form, _changed = await on_form.trigger_ui_effects("salary_structure")
        lines = on_form.salary_lines
        self.assertEqual(len(lines), 2)
        self.assertEqual({l.amount for l in lines}, {3000.0, 1000.0})

    async def test_a_saved_contracts_form_seeds_its_grid_when_the_lines_are_not_posted(self):
        """A saved contract with no salary lines yet: picking its structure on the form must
        fill the grid, whether or not the browser posted the (empty) grid."""
        st = await self._structure()
        contract = await self._contract(await self._emp())
        on_form = await get_model("Contract").new({"id": contract.id, "salary_structure": st.id}, False)
        on_form, _changed = await on_form.trigger_ui_effects("salary_structure")
        self.assertEqual(len(on_form.salary_lines), 2)

    async def test_reseed_clears_when_structure_removed(self):
        st = await self._structure()
        on_form = await get_model("Contract").new({"employee": (await self._emp()).id, "salary_structure": st.id}, False)
        on_form, _changed = await on_form.trigger_ui_effects("salary_structure")
        self.assertEqual(len(on_form.salary_lines), 2)
        on_form.salary_structure = None
        on_form, _changed = await on_form.trigger_ui_effects("salary_structure")
        self.assertEqual(on_form.salary_lines, [])

    async def _lines(self, contract):
        lines = await get_model("ContractSalaryLine").filter(contract=contract.id).prefetch_related("component").all()
        return {line.component.code: line.amount for line in lines}, len(lines)

    async def test_a_contract_made_anywhere_has_a_line_per_component(self):
        st = await self._structure()
        contract = await self._contract(await self._emp(), salary_structure=st.id)
        self.assertEqual(await self._lines(contract), ({"basic": 3000.0, "housing": 1000.0}, 2))

    async def test_a_line_for_a_component_the_contract_has_replaces_it(self):
        st = await self._structure()
        contract = await self._contract(await self._emp(), salary_structure=st.id)
        housing = await get_model("SalaryComponent").filter(structure=st.id, code="housing").first()
        # An import sending the employee's housing: no second housing line to choose between.
        await get_model("ContractSalaryLine").create(contract=contract.id, component=housing.id, amount=2500)
        self.assertEqual(await self._lines(contract), ({"basic": 3000.0, "housing": 2500.0}, 2))

    async def test_a_component_outside_the_structure_is_refused(self):
        st, other = await self._structure(), await self._structure()
        contract = await self._contract(await self._emp(), salary_structure=st.id)
        foreign = await get_model("SalaryComponent").filter(structure=other.id, code="housing").first()
        with self.assertRaises(FullfinityError) as refused:
            await get_model("ContractSalaryLine").create(contract=contract.id, component=foreign.id, amount=10)
        self.assertIn("not part of this contract's salary structure", str(refused.exception))

    async def test_the_structure_gaining_or_losing_a_component_reaches_its_contracts(self):
        st = await self._structure()
        contract = await self._contract(await self._emp(), salary_structure=st.id)
        Comp = get_model("SalaryComponent")
        transport = (await Comp.create(structure=st.id, name="Transport", code="transport",
                                       component_type="Allowance", default_amount=300, sequence=30))[0]
        self.assertEqual((await self._lines(contract))[0]["transport"], 300.0)
        await Comp.delete([await Comp.filter(id=transport.id).first()])
        self.assertEqual(await self._lines(contract), ({"basic": 3000.0, "housing": 1000.0}, 2))

    async def test_a_component_moved_to_another_structure_moves_with_it(self):
        st, other = await self._structure(), await self._structure()
        contract = await self._contract(await self._emp(), salary_structure=st.id)
        other_contract = await self._contract(await self._emp(), salary_structure=other.id)
        Comp = get_model("SalaryComponent")
        housing = await Comp.filter(structure=st.id, code="housing").first()
        await Comp.update([housing], structure=other.id, code="housing_2")
        self.assertEqual((await self._lines(contract))[1], 1)
        self.assertEqual((await self._lines(other_contract))[1], 3)

    async def test_a_removed_row_comes_back(self):
        st = await self._structure()
        contract = await self._contract(await self._emp(), salary_structure=st.id)
        housing = await get_model("ContractSalaryLine").filter(contract=contract.id, component__code="housing").first()
        C = get_model("Contract")
        await C.update([await C.filter(id=contract.id).first()], salary_lines=[["delete", [housing.id]]])
        self.assertEqual(await self._lines(contract), ({"basic": 3000.0, "housing": 1000.0}, 2))

    async def test_the_form_replacing_its_grid_leaves_one_line_each(self):
        """A reseeded grid is saved as new rows and the old ones deleted — in whichever order
        the browser sends them, the contract ends with one line per component."""
        st = await self._structure()
        Comp = get_model("SalaryComponent")
        basic = await Comp.filter(structure=st.id, code="basic").first()
        housing = await Comp.filter(structure=st.id, code="housing").first()
        C = get_model("Contract")
        for creates_first in (True, False):
            contract = await self._contract(await self._emp(), salary_structure=st.id)
            old = [line.id for line in await get_model("ContractSalaryLine").filter(contract=contract.id).all()]
            creates = [["create", {"component": basic.id, "amount": 4000}],
                       ["create", {"component": housing.id, "amount": 1500}]]
            delete = [["delete", old]]
            await C.update([await C.filter(id=contract.id).first()],
                           salary_lines=creates + delete if creates_first else delete + creates)
            self.assertEqual(await self._lines(contract), ({"basic": 4000.0, "housing": 1500.0}, 2))

    async def test_a_new_contract_saved_with_its_grid(self):
        st = await self._structure()
        basic = await get_model("SalaryComponent").filter(structure=st.id, code="basic").first()
        contract = await self._contract(await self._emp(), salary_structure=st.id,
                                        salary_lines=[["create", {"component": basic.id, "amount": 5000}]])
        self.assertEqual(await self._lines(contract), ({"basic": 5000.0, "housing": 1000.0}, 2))

    async def test_override_line_persists_on_contract(self):
        st = await self._structure()
        contract = await self._contract(await self._emp(), salary_structure=st.id)
        Comp = get_model("SalaryComponent")
        housing = await Comp.filter(structure=st.id, code="housing").first()
        Line = get_model("ContractSalaryLine")
        await Line.create(contract=contract.id, component=housing.id, amount=2500)
        self.assertEqual((await self._lines(contract))[0]["housing"], 2500.0)


class TestContractControlledEdits(ContractBase):
    """The ended-contract freezes (`_controlled_edits`), checked as a real Contract Manager —
    the harness's ambient elevate() bypasses the freeze. Every lifecycle button that moves an
    already-frozen contract on (run again, cancel, reset to draft) must still go through."""

    ROLE = "contract_manager"

    async def _fresh(self, contract):
        return await get_model("Contract").filter(id=contract.id).first()

    async def test_running_contract_is_amended_in_place(self):
        C = get_model("Contract")
        c = await self._contract(await self._emp(), wage=3000)
        async with self.act_as_role(self.ROLE):
            await C.action_run([await self._fresh(c)])
            await C.update([await self._fresh(c)], wage=3500, date_end=date(2025, 12, 31))
        self.assertEqual((await self._fresh(c)).wage, 3500)

    async def test_expired_contract_is_frozen_but_can_run_again(self):
        C = get_model("Contract")
        c = await self._contract(await self._emp(), wage=3000)
        async with self.act_as_role(self.ROLE):
            await C.action_run([await self._fresh(c)])
            await C.action_expire([await self._fresh(c)])
            self.assertEqual((await self._fresh(c)).state, "Expired")
            with self.assertRaises(UserError):
                await C.update([await self._fresh(c)], wage=9999)
            with self.assertRaises(UserError):
                await C.delete([await self._fresh(c)])
            await C.action_run([await self._fresh(c)])
        fresh = await self._fresh(c)
        self.assertEqual((fresh.state, fresh.wage), ("Running", 3000))

    async def test_superseded_contract_expires_and_freezes(self):
        C = get_model("Contract")
        emp = await self._emp()
        c1 = await self._contract(emp)
        c2 = await self._contract(emp)
        async with self.act_as_role(self.ROLE):
            await C.action_run([await self._fresh(c1)])
            await C.action_run([await self._fresh(c2)])
            self.assertEqual((await self._fresh(c1)).state, "Expired")
            with self.assertRaises(UserError):
                await C.update([await self._fresh(c1)], name="Edited")

    async def test_cancelled_contract_is_frozen_until_reset(self):
        C = get_model("Contract")
        c = await self._contract(await self._emp(), wage=3000)
        async with self.act_as_role(self.ROLE):
            await C.action_run([await self._fresh(c)])
            await C.action_cancel([await self._fresh(c)])
            with self.assertRaises(UserError):
                await C.update([await self._fresh(c)], wage=4000)
            await C.action_reset_to_draft([await self._fresh(c)])
            await C.update([await self._fresh(c)], wage=4000)
        fresh = await self._fresh(c)
        self.assertEqual((fresh.state, fresh.wage), ("Draft", 4000))


class TestHireDateFromContracts(ContractBase):
    """An employee recorded before Date of Joining was required is dated on upgrade from
    their first contract that ran (the engine backfills the field from its default)."""

    async def test_first_non_cancelled_contract_starts_service(self):
        emp = (await self._emp())[0]
        C = get_model("Contract")
        await C.create(employee=emp.id, date_start=date(2019, 5, 1), state="Cancelled")
        await C.create(employee=emp.id, date_start=date(2021, 3, 1))
        await C.create(employee=emp.id, date_start=date(2020, 7, 15))
        self.assertEqual(await emp._default_hire_date(), date(2020, 7, 15))

    async def test_no_contract_falls_back_to_the_day_added(self):
        from fullfinity.engine.base import company_date
        emp = (await self._emp())[0]
        self.assertEqual(
            await emp._default_hire_date(), await company_date(emp.created_date, emp.company_id)
        )
