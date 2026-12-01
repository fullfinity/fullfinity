# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

from ._fleet import running_fleet_count


class ProductRentalAsset(Model):
    """A fleet item cannot be moved into a category that values its stock, while its units
    are fixed assets — the same contradiction as switching its category's valuation."""

    __inherit__ = "Product"

    async def update(cls, records, **vals):
        if vals.get("category"):
            category_id = vals["category"] if isinstance(vals["category"], int) else vals["category"].id
            category = await get_model("ProductCategory").filter(id=category_id).first()
            if category and category.inventory_valuation == "Automated":
                for record in records:
                    if not record.track_inventory:
                        continue
                    count = await running_fleet_count(Q(rental_variant__product=record.id))
                    if count:
                        raise UserError(
                            t_plural(
                                "{product} has {count} unit carried as a fixed asset, so it can't "
                                "move to '{category}', which values its stock. Choose a category "
                                "whose Stock Valuation is Quantity Only.",
                                "{product} has {count} units carried as fixed assets, so it can't "
                                "move to '{category}', which values its stock. Choose a category "
                                "whose Stock Valuation is Quantity Only.",
                                count=count,
                                product=record.name,
                                category=category.name,
                            )
                        )
        return await super().update(records, **vals)
