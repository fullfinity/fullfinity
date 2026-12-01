# SPDX-License-Identifier: Apache-2.0
"""One Contact, and one login, per person.

`work_contact` used to be a picker on the employee form that nothing ever filled in, so
everything reading it silently did nothing: the payee on an expense payable stayed null
(and the aged payables report filters `contact_id IS NOT NULL`, so the liability had no
name), an employee followed none of their own documents, and the schedule publish notice
reached no one. It is resolved by the system now — and the whole rule is MATCH BEFORE
MINT, for contacts and for logins alike, because the failure mode of getting it wrong is
one human appearing in the system twice.

Every case here fails silently: a duplicate contact looks like a working system until
someone asks what they owe a person and gets two half-answers.
"""

from fullfinity.engine.base import Q, get_model
from fullfinity.engine.testing import TestCase


class TestEmployeeWorkContact(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        cls.company = await get_model("Company").filter().first()

    async def _employee(self, **vals):
        created = await get_model("Employee").create(company=self.company, **vals)
        return await get_model("Employee").filter(id=created[0].id).first()

    async def test_an_employee_gets_a_contact_without_anyone_filling_a_field(self):
        employee = await self._employee(name="Identity Fresh", work_email="fresh@example.com")
        self.assertIsNotNone(employee.work_contact_id)
        await employee.fetch_related("work_contact")
        self.assertEqual(employee.work_contact.email, "fresh@example.com")
        self.assertEqual(employee.work_contact.entity_type, "Person")
        # Master data. Stamping the employee's company on it would hide the person from
        # every other company in the group — the bug Contact.company has no default for.
        self.assertIsNone(employee.work_contact.company_id)
        # And it stays out of the customer/vendor pickers, which filter on these.
        self.assertFalse(employee.work_contact.is_customer)
        self.assertFalse(employee.work_contact.is_vendor)

    async def test_an_employee_with_no_work_email_still_gets_one(self):
        # A journal partner does not need an address: the aged-payables line wants a name.
        employee = await self._employee(name="Identity No Email")
        self.assertIsNotNone(employee.work_contact_id)

    async def test_a_rehire_reuses_the_contact_instead_of_splitting_the_person(self):
        first = await self._employee(name="Identity Rehire", work_email="rehire@example.com")
        second = await self._employee(name="Identity Rehire", work_email="rehire@example.com")
        self.assertEqual(first.work_contact_id, second.work_contact_id)
        self.assertEqual(
            await get_model("Contact").filter(Q(email__iexact="rehire@example.com")).count(), 1
        )

    async def test_an_employee_with_a_login_adopts_that_login_s_contact(self):
        user = await get_model("User").create(
            name="Identity Linked", email="linked@example.com", default_company=self.company,
        )
        await user[0].fetch_related("contact")
        employee = await self._employee(
            name="Identity Linked", work_email="linked@example.com", user=user[0],
        )
        # The login already carried an identity; a second row would split the person.
        self.assertEqual(employee.work_contact_id, user[0].contact.id)

    async def test_a_caller_supplied_contact_is_never_overwritten(self):
        contact = await get_model("Contact").create(
            name="Identity Explicit", email="explicit@example.com", entity_type="Person",
        )
        employee = await self._employee(
            name="Identity Explicit", work_email="different@example.com", work_contact=contact[0],
        )
        self.assertEqual(employee.work_contact_id, contact[0].id)


class TestWorkEmailSync(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        cls.company = await get_model("Company").filter().first()

    async def _employee(self, **vals):
        created = await get_model("Employee").create(company=self.company, **vals)
        return await get_model("Employee").filter(id=created[0].id).first()

    async def test_changing_the_work_email_moves_the_contact_with_it(self):
        employee = await self._employee(name="Sync Owner", work_email="before@example.com")
        await get_model("Employee").update([employee], work_email="after@example.com")
        employee = await get_model("Employee").filter(id=employee.id).first()
        await employee.fetch_related("work_contact")
        self.assertEqual(employee.work_contact.email, "after@example.com")

    async def test_it_does_not_overwrite_an_address_somebody_else_set(self):
        # The contact may be shared — the person's login, or an address-book entry for a
        # customer who also works here. Rewriting their address from an HR field would be
        # a silent write to a record HR does not own.
        contact = await get_model("Contact").create(
            name="Sync Shared", email="theirs@example.com", entity_type="Person",
        )
        employee = await self._employee(name="Sync Shared", work_contact=contact[0])
        await get_model("Employee").update([employee], work_email="hr@example.com")
        refreshed = await get_model("Contact").filter(id=contact[0].id).first()
        self.assertEqual(refreshed.email, "theirs@example.com")


class TestCreateUserAction(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        cls.company = await get_model("Company").filter().first()

    async def _employee(self, **vals):
        created = await get_model("Employee").create(company=self.company, **vals)
        return await get_model("Employee").filter(id=created[0].id).first()

    async def test_creating_a_login_reuses_the_employees_own_contact(self):
        Employee = get_model("Employee")
        employee = await self._employee(name="Login Fresh", work_email="loginfresh@example.com")
        before = await get_model("Contact").filter(Q(email__iexact="loginfresh@example.com")).count()

        await Employee.action_create_user([employee])

        employee = await Employee.filter(id=employee.id).first()
        self.assertIsNotNone(employee.user_id)
        user = await get_model("User").filter(id=employee.user_id).prefetch_related("contact").first()
        # `User.create` mints a Contact when given none — passing the employee's is what
        # keeps one identity instead of two.
        self.assertEqual(user.contact.id, employee.work_contact_id)
        after = await get_model("Contact").filter(Q(email__iexact="loginfresh@example.com")).count()
        self.assertEqual(before, after)

    async def test_an_account_already_on_that_address_is_linked_not_duplicated(self):
        Employee = get_model("Employee")
        existing = await get_model("User").create(
            name="Login Existing", email="loginexisting@example.com", default_company=self.company,
        )
        employee = await self._employee(name="Login Existing", work_email="loginexisting@example.com")

        await Employee.action_create_user([employee])

        employee = await Employee.filter(id=employee.id).first()
        # A second login costs a seat and splits the person's access.
        self.assertEqual(employee.user_id, existing[0].id)
        self.assertEqual(
            await get_model("User").filter(Q(email__iexact="loginexisting@example.com")).count(), 1
        )

    async def test_an_employee_with_no_work_email_is_reported_not_silently_skipped(self):
        Employee = get_model("Employee")
        employee = await self._employee(name="Login No Email")
        result = await Employee.action_create_user([employee])
        employee = await Employee.filter(id=employee.id).first()
        self.assertIsNone(employee.user_id)
        # An action whose only outcomes are silence and an exception cannot report this.
        self.assertEqual(result["type"], "notify")
        self.assertIn("no work email", result["message"])
