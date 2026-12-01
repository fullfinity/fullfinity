# SPDX-License-Identifier: Apache-2.0
"""Fixture for the `declare_existing_payslip_input_codes` data migration.

Payslip inputs used to carry a free-form code. They are now a declared vocabulary (Payslip
Input Types), and a formula may only name declared codes. An input entered before has a
code and no type; the hook declares a type per code and links the inputs to it.

Run: ./fullfinity-server -c config.yaml test --module hr_payroll -k input_codes_migration
"""
import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase
from fullfinity.modules.hr_payroll.migrations import declare_existing_payslip_input_codes


class TestPayslipInputCodesMigration(TestCase):
    async def _legacy_input(self, code, name):
        """An input as an older database holds it: a code, and no input type."""
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}")
        slip = await get_model("Payslip").create(
            employee=emp.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 31))
        InputType = get_model("PayslipInputType")
        scaffold = (await InputType.create(name="Scaffold", code=code))[0]
        line = (await get_model("PayslipInput").create(
            payslip=slip.id, input_type=scaffold.id, name=name, amount=10))[0]
        env = env_ctx.get()
        # Wind it back to the pre-vocabulary shape the hook exists for.
        await env.conn.execute("UPDATE payslipinput SET input_type_id = NULL WHERE id = $1", line.id)
        await env.conn.execute("DELETE FROM payslipinputtype WHERE id = $1", scaffold.id)
        return line

    async def test_declares_a_type_per_code_and_links_the_inputs(self):
        line = await self._legacy_input("legacy_spot_award", "Spot award")

        await declare_existing_payslip_input_codes(self.env)

        declared = await get_model("PayslipInputType").filter(code="legacy_spot_award").get()
        self.assertEqual(declared.name, "Spot award")
        fresh = await get_model("PayslipInput").filter(id=line.id).get()
        self.assertEqual(fresh.input_type_id, declared.id)

    async def test_running_it_again_changes_nothing(self):
        await self._legacy_input("legacy_rerun_code", "Rerun")
        await declare_existing_payslip_input_codes(self.env)
        await declare_existing_payslip_input_codes(self.env)
        self.assertEqual(
            await get_model("PayslipInputType").filter(code="legacy_rerun_code").count(), 1)
