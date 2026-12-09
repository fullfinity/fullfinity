# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EmployeeAdvanceExpense(Model):
    """A cash advance is settled by the expense claims that follow it."""

    __inherit__ = "EmployeeAdvance"

    _selection_add = {"recovery_method": ["Expense Claim"]}
    _selection_ondelete = {"recovery_method": {"Expense Claim": "Direct Repayment"}}

    expense_reports = OneToMany("ExpenseReport", related_name="advance", description="Expense Reports")
    expense_report_count = Integer(
        default=0,
        store=False,
        aggregate=Count("expense_reports"),
        description="Expense Reports",
    )

    async def _default_recovery_method(self, kind):
        if kind == "Cash Advance":
            return "Expense Claim"
        return await super()._default_recovery_method(kind)

    async def _check_terms(self):
        await super()._check_terms()
        if self.recovery_method == "Expense Claim" and not self.due_date:
            raise UserError(t("Give the cash advance a due date, so it is clear when its expenses must be claimed."))

    async def action_view_expense_reports(self):
        """Open the expense reports that settle this advance."""
        return await get_action(
            identifier="hr_expense_report_action",
            global_filter=f"Q(advance__id={self.id})",
            ctx={"default_employee": self.employee_id, "default_advance": self.id},
        )
