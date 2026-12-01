# SPDX-License-Identifier: Apache-2.0
from contextvars import ContextVar

from fullfinity.engine.base import *

# Set by CostingMethodWizard.action_confirm around its own write of `costing_method`,
# once it has re-based the cost pools and posted the revaluation. Nothing else may set it.
_costing_switch_ctx: ContextVar[bool] = ContextVar("_costing_switch_ctx", default=False)


class ProductCategoryInventory(Model):
    """Extend ProductCategory with inventory-specific fields."""

    __inherit__ = "ProductCategory"

    costing_method = Selection(
        choices=["Standard", "Average", "FIFO"],
        default="Standard",
        max_length=20,
        description="Costing Method",
        hint="Standard: the product's fixed cost. Average: weighted average of the stock layers. FIFO: first-in, first-out layer consumption.",
    )

    # Whether stock of this category carries VALUE, or only quantity. Equipment held to be
    # rented out (or used) is a fixed asset: its cost lives on the asset, which depreciates
    # it. The warehouse still tracks where each unit is, but its moves must not value it a
    # second time — so a Quantity Only category writes no cost layers, and with none, no
    # valuation entry is ever posted for it.
    inventory_valuation = Selection(
        choices=["Automated", "Quantity Only"],
        default="Automated",
        description="Stock Valuation",
        hint="Automated: stock is valued at cost as it moves; journal entries for that value "
        "are posted only when Automated Inventory Valuation is on in the Inventory settings. "
        "Quantity Only: stock tracks quantities and locations but carries no value — for "
        "equipment whose cost is carried as a fixed asset.",
    )

    # Whether the category's costing method can still be set by hand. Once stock of it is
    # held, the method changes only through Change Costing Method (which re-values that stock
    # at the same time), so the form draws the field read-only instead of letting the user pick
    # a method that the save then refuses.
    holds_stock = Boolean(
        calculate="calc_holds_stock",
        store=False,
        description="Holds Stock",
        hint="Stock of this category is on hand, so its costing method is changed with Change "
        "Costing Method, which re-values that stock at the same time.",
    )

    @Model.calculate()
    async def calc_holds_stock(self):
        records = [record for record in self]
        holding = await get_model("ProductCategory")._categories_with_stock_on_hand([r.id for r in records if r.id])
        for record in records:
            record.holds_stock = record.id in holding

    async def _categories_with_stock_on_hand(cls, category_ids):
        """The ids, among ``category_ids``, of the categories with stock in a cost pool — one
        grouped query for any number of them. The one answer to "is this category's stock
        on hand?", for both the form's lock and the write guard below."""
        if not category_ids:
            return set()
        rows = (
            await get_model("CostLayer")
            .filter(Q(product_variant__product__category__in=list(category_ids)) & Q(remaining_qty__gt=0))
            .order_by()
            .annotate(layers=Count())
            .group_by("product_variant__product__category__id")
            .all()
        )
        return {row["product_variant__product__category__id"] for row in rows if row.get("layers")}

    async def update(cls, records, **vals):
        """Refuse a bare costing-method change on a category that already holds stock.

        The method decides both what an issue is valued at AND what the stock still on hand
        is carried at. Writing the field alone changes only the first: the pool keeps the
        costs it was built with under the old policy, which no longer sum to the value the
        GL was posted from, so every cost read afterwards disagrees with the books with
        nothing raised anywhere. `CostingMethodWizard` does the other half — re-basing each
        pool and posting the difference — and sets the flag below before writing.

        Enforced here rather than on the form, so an import or a direct API call cannot
        route around it either. A category with nothing on hand is unaffected: there is no
        pool to re-base, and setting the method before a category is used is the normal case.
        """
        if "costing_method" in vals and not _costing_switch_ctx.get():
            new_method = vals["costing_method"]
            for record in records:
                if (record.costing_method or "Standard") == new_method:
                    continue
                if await record._has_stock_on_hand():
                    raise UserError(
                        t(
                            "'{category}' has stock on hand — use Change Costing Method on "
                            "the category, which re-values it at the same time.",
                            category=record.name,
                        )
                    )
        return await super().update(records, **vals)

    async def _has_stock_on_hand(self):
        """Whether any product in this category still has stock in a cost pool.

        Asked of the cost ledger rather than of stock levels: the pool is what a costing
        change has to re-base, and stock that never produced a layer (an untracked product)
        has nothing to re-base and nothing to revalue.
        """
        return self.id in await get_model("ProductCategory")._categories_with_stock_on_hand([self.id])

    async def action_change_costing_method(self):
        """Open the costing-method change wizard on this category."""
        return {
            "type": "wizard",
            "model": "CostingMethodWizard",
            "title": t("Change Costing Method"),
            "ctx": {
                "active_id": self.id,
                "default_category": self.id,
            },
        }
