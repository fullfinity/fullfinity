# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

from ._fleet import running_fleet_count


class ProductCategoryRentalAsset(Model):
    """A fleet category cannot go back to valuing its stock while its units are assets."""

    __inherit__ = "ProductCategory"

    async def update(cls, records, **vals):
        if vals.get("inventory_valuation") == "Automated":
            for record in records:
                if record.inventory_valuation == "Automated":
                    continue
                count = await running_fleet_count(
                    Q(rental_variant__product__category=record.id)
                    & Q(rental_variant__product__track_inventory=True)
                )
                if count:
                    raise UserError(
                        t_plural(
                            "'{category}' holds {count} rental unit carried as a fixed asset. "
                            "Its stock can't be valued automatically while the asset carries "
                            "that value — dispose of the asset first.",
                            "'{category}' holds {count} rental units carried as fixed assets. "
                            "Its stock can't be valued automatically while the assets carry "
                            "that value — dispose of the assets first.",
                            count=count,
                            category=record.name,
                        )
                    )
        return await super().update(records, **vals)
