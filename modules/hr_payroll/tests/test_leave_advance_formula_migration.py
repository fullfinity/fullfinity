# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `value_leave_advance_as_salary` data migration.

The shipped Leave Salary (Advance) component used to compute days × wage/30. It now pays
the salary the leave's days would have earned (`leave_advance_pay`). The hook moves a
database still on the old shipped formula onto the new one, and touches nothing else.

Run: ./fullfinity-server -c config.yaml test --module hr_payroll -k leave_advance_formula_migration
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.hr_payroll.migrations import value_leave_advance_as_salary


class TestLeaveAdvanceFormulaMigration(TestCase):
    async def _shipped(self):
        return await get_model("SalaryComponent").filter(
            identifier="hr_payroll_leave_advance_component"
        ).get()

    async def test_moves_the_old_shipped_formula_to_the_new_one(self):
        await (await self._shipped()).update(formula="time_off_days * daily_rate")
        await value_leave_advance_as_salary(self.env)
        self.assertEqual((await self._shipped()).formula, "leave_advance_pay")

    async def test_leaves_any_other_formula_alone(self):
        await (await self._shipped()).update(formula="time_off_days * daily_rate * 0.5")
        await value_leave_advance_as_salary(self.env)
        self.assertEqual((await self._shipped()).formula, "time_off_days * daily_rate * 0.5")

    async def test_running_it_again_changes_nothing(self):
        await value_leave_advance_as_salary(self.env)
        await value_leave_advance_as_salary(self.env)
        self.assertEqual((await self._shipped()).formula, "leave_advance_pay")
