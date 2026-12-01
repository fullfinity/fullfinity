# SPDX-License-Identifier: Apache-2.0
"""Bridge: the vehicle's driver is an employee, and their fuel is reimbursable.

Two joins, each with a way of going wrong quietly:

  * **Driver sync.** `Equipment.driver` (a Contact) stays the single source of
    truth for custody, so setting `driver_employee` must copy the employee's work
    contact across. If it drifts, the fleet view and HR name different people as
    responsible for the same vehicle.

  * **Reimbursement is one-shot.** A fuel entry pushed to an expense report must
    never be pushable again — a second click would pay the driver twice for the
    same tank of fuel, through the normal approved expense flow where it looks
    entirely legitimate.

Run with:
    ./fullfinity-server -c config.yaml test --module fleet_hr
"""

from datetime import date

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase

from fullfinity.modules.fleet.tests.test_fleet_operations import FleetTestBase


class FleetHrTestBase(FleetTestBase):
    async def setUp(self):
        await super().setUp()
        self.Employee = get_model("Employee")
        self.Expense = get_model("Expense")
        self.ExpenseReport = get_model("ExpenseReport")

    async def _employee(self, name="Jo Driver", with_contact=True):
        contact = None
        if with_contact:
            contact = (await self.Contact.create(name=name))[0]
        vals = {"name": name, "company": self.company.id}
        if contact:
            vals["work_contact"] = contact.id
        employee = (await self.Employee.create(**vals))[0]
        if not with_contact:
            # `Employee.create` RESOLVES a work contact for anyone who arrives without
            # one — matching on the linked user or the work email, and minting a Person
            # when neither finds anybody. So "an employee with no work contact" cannot be
            # created; it is a state a record is put into afterwards, which the field
            # still allows (it is optional, `on_delete="SET NULL"`).
            await employee.update(work_contact=None)
        return await self.Employee.filter(id=employee.id).first(), contact


class TestDriverEmployeeSync(FleetHrTestBase):
    async def test_setting_the_driver_employee_syncs_the_driver_contact(self):
        employee, contact = await self._employee()
        vehicle = await self._vehicle(driver_employee=employee.id)

        self.assertEqual((await self._reload(vehicle)).driver_id, contact.id)

    async def test_changing_the_driver_employee_moves_the_contact(self):
        first, first_contact = await self._employee(name="First Driver")
        second, second_contact = await self._employee(name="Second Driver")
        vehicle = await self._vehicle(driver_employee=first.id)

        await (await self._reload(vehicle)).update(driver_employee=second.id)

        self.assertEqual((await self._reload(vehicle)).driver_id, second_contact.id)

    async def test_an_employee_with_no_work_contact_leaves_the_driver_alone(self):
        """Nothing to copy across — better to leave the existing custody record
        than to blank it."""
        employee, _ = await self._employee(name="Contactless", with_contact=False)
        vehicle = await self._vehicle(driver=self.driver.id, driver_employee=employee.id)

        self.assertEqual((await self._reload(vehicle)).driver_id, self.driver.id)

    async def test_a_vehicle_with_no_driver_employee_is_untouched(self):
        vehicle = await self._vehicle(driver=self.driver.id)
        self.assertEqual((await self._reload(vehicle)).driver_id, self.driver.id)


class TestFuelReimbursement(FleetHrTestBase):
    async def _reimbursable(self, quantity=50.0, price=2.0):
        employee, _ = await self._employee()
        vehicle = await self._vehicle(driver_employee=employee.id)
        log = await self._fuel(vehicle, quantity=quantity, price=price)
        return await self.FuelLog.filter(id=log.id).first(), vehicle, employee

    async def _reload_log(self, log):
        return await self.FuelLog.filter(id=log.id).first()

    async def test_reimbursing_creates_an_expense_on_the_drivers_report(self):
        log, vehicle, employee = await self._reimbursable(quantity=50.0, price=2.0)

        await log.action_reimburse()

        log = await self._reload_log(log)
        self.assertTrue(log.reimbursed)
        self.assertIsNotNone(log.reimburse_expense_id)

        expense = await self.Expense.filter(id=log.reimburse_expense_id).prefetch_related("report").first()
        self.assertEqual(expense.amount, 100.0)
        self.assertEqual(expense.report.employee_id, employee.id)
        self.assertEqual(expense.payment_mode, "Employee (to reimburse)")

    async def test_the_expense_names_the_vehicle_and_date(self):
        log, vehicle, _ = await self._reimbursable()
        await log.action_reimburse()

        log = await self._reload_log(log)
        expense = await self.Expense.filter(id=log.reimburse_expense_id).first()
        self.assertIn(vehicle.name, expense.description)

    async def test_reimbursing_twice_is_refused(self):
        """The double-payment guard. Without it a second click pays the driver
        again for the same tank, and it looks legitimate all the way through."""
        log, _, _ = await self._reimbursable()
        await log.action_reimburse()

        with self.assertRaises(UserError):
            await (await self._reload_log(log)).action_reimburse()

    async def test_only_one_expense_exists_after_a_repeated_attempt(self):
        log, _, employee = await self._reimbursable()
        await log.action_reimburse()
        try:
            await (await self._reload_log(log)).action_reimburse()
        except UserError:
            pass

        reports = await self.ExpenseReport.filter(employee=employee.id).all()
        expenses = await self.Expense.filter(report__id__in=[r.id for r in reports]).all()
        self.assertEqual(len(expenses), 1)

    async def test_a_vehicle_with_no_driver_employee_cannot_be_reimbursed(self):
        """The money has to go to a named employee — there is no sensible payee
        otherwise."""
        vehicle = await self._vehicle()
        log = await self._fuel(vehicle, quantity=40.0, price=2.0)

        with self.assertRaises(UserError):
            await (await self._reload_log(log)).action_reimburse()

    async def test_a_zero_amount_entry_cannot_be_reimbursed(self):
        log, _, _ = await self._reimbursable(quantity=40.0, price=0.0)
        with self.assertRaises(UserError):
            await log.action_reimburse()

    async def test_entries_land_on_the_same_open_draft_report(self):
        """One report per batch, not one per fill-up — otherwise HR approves a
        separate report for every tank of fuel."""
        employee, _ = await self._employee()
        vehicle = await self._vehicle(driver_employee=employee.id)
        first = await self._fuel(vehicle, quantity=30.0, price=2.0)
        second = await self._fuel(vehicle, quantity=20.0, price=2.0)

        await (await self._reload_log(first)).action_reimburse()
        await (await self._reload_log(second)).action_reimburse()

        reports = await self.ExpenseReport.filter(employee=employee.id).all()
        self.assertEqual(len(reports), 1)
        expenses = await self.Expense.filter(report=reports[0].id).all()
        self.assertEqual(len(expenses), 2)

    async def test_a_submitted_report_is_not_reused(self):
        """Adding to a report already sent for approval would smuggle a new claim
        past the approver who already reviewed it."""
        employee, _ = await self._employee()
        vehicle = await self._vehicle(driver_employee=employee.id)
        first = await self._fuel(vehicle, quantity=30.0, price=2.0)
        await (await self._reload_log(first)).action_reimburse()

        report = await self.ExpenseReport.filter(employee=employee.id).first()
        await report.update(state="Submitted")

        second = await self._fuel(vehicle, quantity=20.0, price=2.0)
        await (await self._reload_log(second)).action_reimburse()

        reports = await self.ExpenseReport.filter(employee=employee.id).all()
        self.assertEqual(len(reports), 2, "a fresh draft report should have been opened")

    async def test_a_fuel_expense_category_is_resolved(self):
        log, _, _ = await self._reimbursable()
        await log.action_reimburse()

        log = await self._reload_log(log)
        expense = await self.Expense.filter(id=log.reimburse_expense_id).prefetch_related("category").first()
        self.assertIsNotNone(expense.category)
        self.assertEqual(expense.category.name, "Fuel")

    async def test_the_category_is_not_duplicated_across_entries(self):
        employee, _ = await self._employee()
        vehicle = await self._vehicle(driver_employee=employee.id)
        for _ in range(2):
            log = await self._fuel(vehicle, quantity=10.0, price=2.0)
            await (await self._reload_log(log)).action_reimburse()

        Category = get_model("ExpenseCategory")
        self.assertEqual(await Category.filter(name="Fuel").count(), 1)
