# SPDX-License-Identifier: Apache-2.0
"""Date of Joining is the one start of service (time off accrues from it, payroll counts
tenure from it), so an employee always has one: blank used to accrue nothing, forever."""
import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import ValidationError, company_date, company_today, get_model


class TestHireDate(TestCase):
    async def test_new_employee_joins_today(self):
        emp = await get_model("Employee").create(name=f"Joiner {uuid.uuid4().hex[:4]}")
        self.assertEqual(emp.hire_date, await company_today(emp.company_id))

    async def test_new_record_form_shows_today(self):
        new = await get_model("Employee").new({})
        self.assertEqual(new.hire_date, await company_today())

    async def test_cannot_be_cleared(self):
        emp = await get_model("Employee").create(name=f"Joiner {uuid.uuid4().hex[:4]}")
        with self.assertRaises(ValidationError) as caught:
            await emp.update(hire_date=None)
        self.assertIn("Date of Joining", str(caught.exception))

    async def test_existing_record_defaults_to_the_day_it_was_added(self):
        """How employees recorded before the date was required are dated on upgrade."""
        emp = (await get_model("Employee").create(name=f"Old {uuid.uuid4().hex[:4]}"))[0]
        self.assertEqual(
            await emp._default_hire_date(), await company_date(emp.created_date, emp.company_id)
        )
