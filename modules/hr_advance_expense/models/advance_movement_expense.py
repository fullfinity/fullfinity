# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class AdvanceMovementExpense(Model):
    """An Expense Settlement movement names the expense report that settled it."""

    __inherit__ = "AdvanceMovement"

    expense_report = ManyToOne(
        "ExpenseReport", related_name="advance_movements", on_delete="SET NULL", description="Expense Report",
    )
