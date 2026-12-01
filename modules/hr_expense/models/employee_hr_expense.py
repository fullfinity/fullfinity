# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EmployeeExpenseLink(Model):
    """The employee form's Expenses button: how many this employee has, and the list of them."""

    __inherit__ = "Employee"

    expense_reports = OneToMany("ExpenseReport", related_name="employee", description="Expenses")
    expense_report_count = Integer(
        default=0,
        store=False,
        aggregate=Count("expense_reports"),
        description="Expenses",
    )

    async def action_view_expense_reports(self):
        """Open this employee's expenses."""
        return await get_action(
            identifier="hr_expense_report_action",
            global_filter=f"Q(employee__id={self.id})",
            ctx={"default_employee": self.id},
        )
