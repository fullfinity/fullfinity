# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action


class FuelLogFleetHr(Model):
    """Lets a fuel entry the driver paid for become a reimbursable expense. The
    driver must be linked to an employee (via the vehicle's `driver_employee`); the
    expense lands on that employee's open draft report so HR approves and reimburses
    it through the normal expense flow — no separate money path."""

    __inherit__ = "FuelLog"

    reimbursed = Boolean(
        default=False,
        description="Reimbursed",
        hint="Set once this fuel entry has been pushed to an expense report.",
    )
    reimburse_expense = ManyToOne(
        "Expense",
        related_name="fuel_logs",
        on_delete="SET NULL",
        description="Expense",
    )

    async def action_reimburse(self):
        """Create an employee expense for this fuel entry and open the report.
        Runs as the current user, so it is subject to their expense access."""
        if self.reimbursed:
            raise UserError("This fuel entry has already been reimbursed.")
        await self.fetch_related("vehicle", "currency")
        vehicle = self.vehicle
        if not vehicle:
            raise UserError("Fuel entry has no vehicle.")
        await vehicle.fetch_related("driver_employee")
        employee = vehicle.driver_employee
        if not employee:
            raise UserError(
                "Assign a driver employee on the vehicle before reimbursing fuel."
            )
        if not self.total or self.total <= 0:
            raise UserError("Fuel entry has no amount to reimburse.")

        report = await self._open_draft_report(employee)
        category = await self._fuel_category()
        Expense = get_model("Expense")
        expense = await Expense.create(
            report=report.id,
            # No date in the text: the expense carries `date` itself, shown per reader.
            description=t("Fuel — {vehicle}", vehicle=vehicle.name),
            category=category.id,
            date=self.date,
            amount=self.total,
            currency=self.currency_id,
            payment_mode="Employee (to reimburse)",
        )
        await self.update(reimbursed=True, reimburse_expense=expense[0].id)
        return await get_action(
            identifier="hr_expense_report_action",
            model="ExpenseReport",
            record_id=report.id,
        )

    async def _open_draft_report(self, employee):
        """The employee's newest open draft report, or a fresh one."""
        Report = get_model("ExpenseReport")
        report = (
            await Report.filter(employee=employee, state="Draft")
            .order_by("id DESC")
            .first()
        )
        if report:
            return report
        return (
            await Report.create(
                name=f"Fleet Fuel — {employee.name}",
                employee=employee.id,
                currency=self.currency_id,
            )
        )[0]

    async def _fuel_category(cls):
        Category = get_model("ExpenseCategory")
        category, _created = await Category.get_or_create(
            name="Fuel", defaults={"active": True}
        )
        return category
