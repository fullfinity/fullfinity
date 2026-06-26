from fullfinity.engine.base import *


class ExpenseCategory(Model):
    """A class of expense (Travel, Meals, Software, …) tied to the GL expense
    account its amounts post to."""

    _verbose_name = "Expense Category"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Category")
    active = Boolean(default=True, description="Active")
    account = ManyToOne(
        "Account",
        related_name="expense_categories",
        required=True,
        on_delete="RESTRICT",
        description="Expense Account",
    )
