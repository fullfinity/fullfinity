# SPDX-License-Identifier: Apache-2.0
"""Fixture tests for hr `data` ledger hooks (schema_changes.yaml).

Each `data` entry runs a hand-written hook whose correctness is only checkable by example,
so the schema gate requires a fixture that exercises it on a real database.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.hr.migrations import backfill_employee_work_contacts


class BackfillEmployeeWorkContactsTest(TestCase):
    """`data` id=1: give every existing employee the work contact they now get on create.

    Nothing ever filled the old hand-managed picker, so every consumer of it silently did
    nothing — the payee on an expense payable, an employee following their own documents,
    the schedule publish notice. New employees resolve it in `create`; this repairs the
    rows that predate that.
    """

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        cls.company = await get_model("Company").filter().first()

    async def _employee_without_contact(self, **vals):
        """An employee as the OLD code left it: no work contact at all. `create` resolves
        one now, so the pre-migration state has to be put back deliberately."""
        Employee = get_model("Employee")
        created = await Employee.create(company=self.company, **vals)
        await Employee.update([created[0]], work_contact=None)
        return await Employee.filter(id=created[0].id).first()

    async def test_hook_links_a_contact_matched_on_the_work_email(self):
        Contact = get_model("Contact")
        existing = await Contact.create(
            name="Replay Already Known", email="replay.known@example.com", entity_type="Person",
        )
        employee = await self._employee_without_contact(
            name="Replay Already Known", work_email="replay.known@example.com",
        )
        self.assertIsNone(employee.work_contact_id)

        await backfill_employee_work_contacts(None)

        employee = await get_model("Employee").filter(id=employee.id).first()
        # Matched, not duplicated — the person was already in the address book.
        self.assertEqual(employee.work_contact_id, existing[0].id)

    async def test_hook_creates_one_for_an_employee_with_no_match(self):
        employee = await self._employee_without_contact(
            name="Replay Unknown Person", work_email="replay.unknown@example.com",
        )
        await backfill_employee_work_contacts(None)
        employee = await get_model("Employee").filter(id=employee.id).first()
        self.assertIsNotNone(employee.work_contact_id)
        await employee.fetch_related("work_contact")
        self.assertEqual(employee.work_contact.email, "replay.unknown@example.com")
        # Master data: a contact stamped with the employee's company would be invisible to
        # every other company in the group.
        self.assertIsNone(employee.work_contact.company_id)

    async def test_hook_is_idempotent(self):
        employee = await self._employee_without_contact(
            name="Replay Idempotent", work_email="replay.idem@example.com",
        )
        await backfill_employee_work_contacts(None)
        first = (await get_model("Employee").filter(id=employee.id).first()).work_contact_id
        await backfill_employee_work_contacts(None)
        again = (await get_model("Employee").filter(id=employee.id).first()).work_contact_id
        self.assertEqual(first, again)
        # And no second row for the same person.
        matches = await get_model("Contact").filter(email__iexact="replay.idem@example.com").count()
        self.assertEqual(matches, 1)
