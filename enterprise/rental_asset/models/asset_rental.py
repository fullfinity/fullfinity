# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class AssetRental(Model):
    """A fixed asset can be one unit of the rental fleet.

    Equipment held to be rented out is property, plant and equipment, not stock for sale: it
    is carried at cost and depreciated over its useful life, while the rentals it earns are
    income. Linking each unit's asset to the rental item makes that explicit — the asset's
    board depreciates it, and a unit lost on rent disposes of exactly one of them.

    One asset per unit: a unit is what gets lost, sold or scrapped, and an asset is disposed
    of whole. Where the warehouse also tracks the units, it tracks their quantity only — the
    asset is what carries the value (see the rental_asset_inventory bridge).
    """

    __inherit__ = "Asset"

    rental_variant = ManyToOne(
        "ProductVariant",
        related_name="fleet_assets",
        on_delete="RESTRICT",
        description="Rental Item",
        hint="The rental item this asset is one unit of. A unit lost on rent disposes of its asset.",
        filter="Q(product__is_rentable=True)",
    )
