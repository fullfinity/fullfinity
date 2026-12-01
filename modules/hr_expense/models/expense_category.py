# SPDX-License-Identifier: Apache-2.0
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
        filter="Q(type__in=['Expense', 'Cost of Revenue'])",
    )

    async def _default_get(cls, context=None):
        # A new category opens with its expense account pre-filled from the role (editable).
        defaults = await super()._default_get(context)
        await get_model("AccountRole").apply_role_defaults(
            defaults, {"account": "default_expense"}
        )
        return defaults
