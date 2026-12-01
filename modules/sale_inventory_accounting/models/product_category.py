# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ProductCategorySaleInventoryAccounting(Model):
    """Extends ProductCategory with the Deferred COGS interim account used when a
    company runs perpetual valuation AND sells stockable goods. A sale-linked delivery
    parks its cost here (Dr Deferred COGS / Cr Stock Valuation) instead of expensing it,
    and the customer invoice recognizes it to COGS. Read only when the company has
    ``perpetual_inventory`` enabled; a blank field resolves the ``deferred_cogs`` role.
    """

    __inherit__ = "ProductCategory"

    deferred_cogs_account = ManyToOne(
        "Account",
        related_name="deferred_cogs_categories",
        description="Deferred COGS Account",
        hint="Interim asset account holding the cost of delivered-but-not-yet-invoiced "
        "goods in this category, recognized to COGS when the customer invoice posts",
        company_scoped=True,
        on_delete="SET NULL",
        filter="Q(type__in=['Current Assets', 'Non-Current Assets'])",
    )

    async def _default_get(cls, context=None):
        """Seed a new category's Deferred COGS account from the company's `deferred_cogs`
        role, mirroring how invoicing/inventory_accounting seed their category accounts.
        A per-category account is a genuine narrowing of the role — this default just
        saves retyping the company's own answer on every category."""
        defaults = await super()._default_get(context)
        if defaults.get("deferred_cogs_account"):
            return defaults

        return await get_model("AccountRole").apply_role_defaults(
            defaults,
            {"deferred_cogs_account": "deferred_cogs"},
            company_id=env_ctx.get().company_id,
        )
