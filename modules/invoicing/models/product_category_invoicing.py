# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductCategoryInvoicing(Model):
    """
    Extends ProductCategory with accounting fields for invoicing.
    """

    __inherit__ = "ProductCategory"

    income_account = ManyToOne(
        "Account",
        related_name="income_product_categories",
        description="Income Account",
        hint="Income account for products in this category. Leave blank to use the company's Income account.",
        company_scoped=True,
        on_delete="SET NULL",
        filter="Q(type='Income')",
    )
    expense_account = ManyToOne(
        "Account",
        related_name="expense_product_categories",
        description="Expense Account",
        hint="Expense/COGS account for products in this category. Leave blank to use the company's Expense account.",
        company_scoped=True,
        on_delete="SET NULL",
        filter="Q(type__in=['Expense', 'Cost of Revenue'])",
    )

    async def _default_get(cls, context=None):
        """Seed a new category's income/expense accounts from the company's roles.

        A per-category account is a genuine narrowing of the role (electronics revenue vs
        services revenue); this default just saves retyping the company's own answer on
        every category, and a blank resolution simply leaves the field empty on the form.
        """
        defaults = await super()._default_get(context)

        # Current company for a company-scoped resolution = the user's default company
        # (env.company_id), matching where base Configuration reads/writes it.
        return await get_model("AccountRole").apply_role_defaults(
            defaults,
            {
                "income_account": "default_income",
                "expense_account": "default_expense",
            },
            company_id=env_ctx.get().company_id,
        )
