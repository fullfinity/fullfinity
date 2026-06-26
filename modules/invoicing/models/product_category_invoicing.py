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
        hint="Default income account for products in this category",
        company_scoped=True,
        on_delete="SET NULL",
    )
    expense_account = ManyToOne(
        "Account",
        related_name="expense_product_categories",
        description="Expense Account",
        hint="Default expense account for products in this category",
        company_scoped=True,
        on_delete="SET NULL",
    )

    async def _default_get(cls, context=None):
        """
        Override to set default accounts from invoicing configuration.
        """
        defaults = await super()._default_get(context)

        env = env_ctx.get()
        companies = env.active_company_ids
        company_id = companies[0] if companies else None
        CompanyConfig = get_model("CompanyConfig")

        # Get default income account from configuration
        if not defaults.get("income_account"):
            default_income = await CompanyConfig.get_value("default_income_account", company_id)
            if default_income:
                defaults["income_account"] = default_income

        # Get default expense account from configuration
        if not defaults.get("expense_account"):
            default_expense = await CompanyConfig.get_value("default_expense_account", company_id)
            if default_expense:
                defaults["expense_account"] = default_expense

        return defaults
