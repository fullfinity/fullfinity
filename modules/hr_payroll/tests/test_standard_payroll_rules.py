# SPDX-License-Identifier: Apache-2.0
"""Standard payroll rules — the structures, components and rate tables a payroll
localization ships — are reloaded from its data file on every update, so a law change
reaches every customer. An edit to one would be undone by the next update without a word,
so they are frozen (`is_system` + `_controlled_edits`) and customised by duplicating.

Two of these pin the arrangement itself, because getting it wrong raises nothing:
  - every shipped rule must carry `is_system: true`, or it stays editable and the next
    update silently reverts the edit;
  - a field left editable on a standard record must be one NO data file declares, or the
    next update silently reverts that too.
"""
import glob
import os
import uuid
from datetime import date

import yaml

from fullfinity.engine.base import get_model, FullfinityError
from fullfinity.engine.testing import TestCase

_RULE_TYPES = ("SalaryStructure", "SalaryComponent", "TaxBracketTable", "TaxBracket")
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _shipped_rule_records():
    """(file, record) for every payroll rule a module's data/ folder ships. Demo data is
    the company's to change and is not a standard rule."""
    for path in sorted(
        glob.glob(os.path.join(_ROOT, "modules", "*", "data", "*.yaml"))
        + glob.glob(os.path.join(_ROOT, "enterprise", "*", "data", "*.yaml"))
    ):
        with open(path) as handle:
            records = yaml.safe_load(handle)
        if not isinstance(records, list):
            continue
        for record in records:
            if isinstance(record, dict) and record.get("data_type") in _RULE_TYPES:
                yield os.path.relpath(path, _ROOT), record


class TestStandardRulesArePinned(TestCase):
    async def test_every_shipped_payroll_rule_is_marked_standard(self):
        unmarked = [
            f"{path}: {record.get('identifier')}"
            for path, record in _shipped_rule_records()
            if record.get("is_system") is not True
        ]
        self.assertEqual(unmarked, [], "a shipped payroll rule without `is_system: true` stays "
                         "editable, and the next update silently undoes the edit")

    async def test_no_field_left_editable_is_one_an_update_rewrites(self):
        declared = {}
        for _path, record in _shipped_rule_records():
            declared.setdefault(record["data_type"], set()).update(record)
        for model_name in _RULE_TYPES:
            model = get_model(model_name)
            editable = {
                field
                for rule in model._controlled_edits
                if rule.get("condition") == "Q(is_system=True)"
                for field in rule.get("exclusions", [])
            }
            self.assertEqual(
                sorted(editable & declared.get(model_name, set())), [],
                f"{model_name}: a field editable on a standard record is declared by a data "
                f"file, so the next update would silently put it back",
            )


class TestStandardRules(TestCase):
    async def _standard_structure(self):
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"Std {uuid.uuid4().hex[:4]}", is_system=True, verified=True)
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Fixed", sequence=10, is_system=True)
        await C.create(structure=st.id, name="Housing", code="housing", component_type="Allowance",
                       amount_type="Percentage", rate=25, base_code="basic", sequence=20, is_system=True)
        return await S.filter(id=st.id).first()

    async def test_a_standard_rule_cannot_be_edited_or_deleted(self):
        st = await self._standard_structure()
        housing = await get_model("SalaryComponent").filter(structure=st.id, code="housing").first()
        async with self.act_as_role("payroll_manager"):
            with self.assertRaises(FullfinityError) as edit:
                await housing.update(rate=30)
            self.assertIn("standard component", str(edit.exception))
            with self.assertRaises(FullfinityError):
                await get_model("SalaryComponent").delete([housing])
            with self.assertRaises(FullfinityError):
                await get_model("SalaryStructure").delete([st])
            # What no data file declares stays the company's to set.
            await st.update(tax_year="2026")
        self.assertEqual((await get_model("SalaryStructure").filter(id=st.id).first()).tax_year, "2026")

    async def test_a_duplicate_is_the_companys_own_and_editable(self):
        st = await self._standard_structure()
        copy = await st.clone()
        self.assertFalse(copy.is_system)
        comps = await get_model("SalaryComponent").filter(structure=copy.id).all()
        self.assertEqual(sorted(c.code for c in comps), ["basic", "housing"])
        self.assertFalse(any(c.is_system for c in comps))
        housing = next(c for c in comps if c.code == "housing")
        async with self.act_as_role("payroll_manager"):
            await housing.update(rate=30)
        self.assertEqual((await get_model("SalaryComponent").filter(id=housing.id).first()).rate, 30)

    async def test_a_duplicated_table_gets_its_own_code(self):
        T = get_model("TaxBracketTable")
        code = f"std_{uuid.uuid4().hex[:6]}"
        table = (await T.create(name="Std rates", code=code, is_system=True))[0]
        await get_model("TaxBracket").create(table=table.id, from_amount=0, rate=5, is_system=True)
        copy = await table.clone()
        self.assertEqual(copy.code, f"{code}_copy")
        self.assertFalse(copy.is_system)
        with self.assertRaises(FullfinityError):  # one code, one table a formula can mean
            await T.create(name="Clash", code=code)

    async def test_moving_contracts_to_a_duplicate_keeps_each_employees_pay(self):
        st = await self._standard_structure()
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}")
        Contract = get_model("Contract"); Line = get_model("ContractSalaryLine")
        contract = (await Contract.create(employee=emp.id, date_start=date(2024, 1, 1), wage=8000,
                                          salary_structure=st.id))[0]
        basic = await get_model("SalaryComponent").filter(structure=st.id, code="basic").first()
        await Line.create(contract=contract.id, component=basic.id, amount=6000, amount_type="Fixed")
        copy = await st.clone()
        # A bulk edit: the structure changes and nobody re-enters the lines.
        await Contract.update([await Contract.filter(id=contract.id).first()], salary_structure=copy.id)
        lines = await Line.filter(contract=contract.id).prefetch_related("component").all()
        self.assertEqual({l.component.structure_id for l in lines}, {copy.id})
        self.assertEqual(next(l.amount for l in lines if l.component.code == "basic"), 6000)

    async def test_the_form_keeps_each_employees_pay_when_the_structure_changes(self):
        """Through the form's own path: the browser posts the record with its grid rows,
        the server rebuilds it with `new()` and fires the effect."""
        st = await self._standard_structure()
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}")
        Contract = get_model("Contract"); Line = get_model("ContractSalaryLine")
        contract = (await Contract.create(employee=emp.id, date_start=date(2024, 1, 1), wage=8000,
                                          salary_structure=st.id))[0]
        basic = await get_model("SalaryComponent").filter(structure=st.id, code="basic").first()
        line = (await Line.create(contract=contract.id, component=basic.id, amount=6000, amount_type="Fixed"))[0]
        copy = await st.clone()
        on_form = await Contract.new({
            "id": contract.id, "employee": emp.id, "wage": 8000, "salary_structure": copy.id,
            "salary_lines": [{"id": line.id, "component": basic.id, "amount": 6000, "amount_type": "Fixed"}],
        }, False)
        on_form, _changed = await on_form.trigger_ui_effects("salary_structure")
        rows = {(await get_model("SalaryComponent").filter(id=l.component_id).first()).code: l.amount
                for l in on_form.salary_lines}
        self.assertEqual(rows.get("basic"), 6000)

    async def test_a_new_contracts_form_seeds_its_grid(self):
        st = await self._standard_structure()
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}")
        on_form = await get_model("Contract").new({"employee": emp.id, "wage": 8000, "salary_structure": st.id}, False)
        on_form, _changed = await on_form.trigger_ui_effects("salary_structure")
        self.assertEqual(len(on_form.salary_lines), 2)
