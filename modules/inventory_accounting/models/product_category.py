# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ProductCategoryInventoryAccounting(Model):
    """Extends ProductCategory with the accounts used by perpetual inventory
    valuation. These are read only when a company has ``perpetual_inventory``
    enabled; COGS reuses the existing ``expense_account`` from invoicing.
    """

    __inherit__ = "ProductCategory"

    stock_valuation_account = ManyToOne(
        "Account",
        related_name="stock_valuation_categories",
        description="Stock Valuation Account",
        hint="Asset account holding the on-hand value of products in this category",
        company_scoped=True,
        on_delete="SET NULL",
        filter="Q(type__in=['Current Assets', 'Non-Current Assets'])",
    )
    grni_account = ManyToOne(
        "Account",
        related_name="grni_categories",
        description="GRNI Clearing Account",
        hint="Goods-received-not-invoiced (GR/IR) clearing account, credited on receipt and cleared by the vendor bill",
        company_scoped=True,
        on_delete="SET NULL",
        filter="Q(type__in=['Current Liability', 'Current Assets'])",
    )
    stock_adjustment_account = ManyToOne(
        "Account",
        related_name="stock_adjustment_categories",
        description="Inventory Adjustment Account",
        hint="Profit-and-loss account for scrap and inventory count gains/losses",
        company_scoped=True,
        on_delete="SET NULL",
        filter="Q(type__in=['Expense', 'Cost of Revenue', 'Other Income'])",
    )

    async def _default_get(cls, context=None):
        """Seed a new category's stock accounts from the company's roles, mirroring how
        invoicing seeds income/expense. A per-category account is a genuine narrowing of
        the role; this default just saves retyping the company's own answer every time.
        """
        defaults = await super()._default_get(context)

        # Current company for a company-scoped resolution = the user's default company
        # (env.company_id), matching where base Configuration reads/writes it.
        return await get_model("AccountRole").apply_role_defaults(
            defaults,
            {
                "stock_valuation_account": "stock_valuation",
                "grni_account": "grni",
                "stock_adjustment_account": "stock_adjustment",
            },
            company_id=env_ctx.get().company_id,
        )
