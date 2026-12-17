# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class AssetRentalInventory(Model):
    """A fleet unit's value lives on its asset, so its stock must carry none.

    Equipment held for rental is property, plant and equipment whether or not the warehouse
    tracks where it is; inventory is for what is held for sale. The warehouse may track the
    units, but only their quantity: an item whose stock is valued automatically would carry
    the same cost twice — once as stock, once as the asset — and write it off twice when a
    unit is lost. So linking an asset to such an item is refused, with the fix named.
    """

    __inherit__ = "Asset"

    # One asset per unit, and for an item tracked by serial number the unit has a name.
    rental_lot = ManyToOne(
        "Lot",
        related_name="fleet_assets",
        on_delete="RESTRICT",
        description="Serial Number",
        hint="The unit this asset is. A serial lost on rent disposes of exactly its asset.",
        filter="Q(product__variants=rental_variant) & Q(lot_type='Serial')",
    )

    @Model.validate("rental_lot", "rental_variant")
    async def validate_fleet_serial(self):
        if not self.rental_lot_id:
            return
        await self.fetch_related("rental_lot", "rental_variant")
        if not self.rental_variant or self.rental_lot.product_id != self.rental_variant.product_id:
            raise ValidationError(
                t("{serial} is not a serial number of this rental item.", serial=self.rental_lot.name)
            )
        others = Q(rental_lot=self.rental_lot_id) & Q(disposal_entry__isnull=True)
        if self.id:
            others &= ~Q(id=self.id)
        twin = await get_model("Asset").filter(others).first()
        if twin:
            raise ValidationError(
                t("{serial} is already the unit of {asset}.", serial=self.rental_lot.name, asset=twin.name)
            )

    @Model.validate("rental_variant")
    async def validate_fleet_stock_is_quantity_only(self):
        if not self.rental_variant_id:
            return
        await self.fetch_related("rental_variant", "rental_variant__product", "rental_variant__product__category")
        product = self.rental_variant.product
        if not product or not product.track_inventory:
            return
        category = product.category
        if not category or category.inventory_valuation != "Quantity Only":
            raise ValidationError(
                t(
                    "{product}'s stock is valued automatically, so a fixed asset would carry its "
                    "cost a second time. Set Stock Valuation on its category to Quantity Only, or "
                    "move it to a fleet category that is — the asset then carries the value and "
                    "the warehouse tracks where each unit is.",
                    product=product.name,
                )
            )
