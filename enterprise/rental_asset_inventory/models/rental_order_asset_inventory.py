# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class RentalOrderAssetInventory(Model):
    """A serial lost on rent disposes of that serial's own asset.

    The return names which units the customer kept (see rental_inventory), and a fleet
    asset of a serial-tracked item names the serial it is — so the loss is the asset of
    exactly those serials, not the oldest of the fleet. Only units with no serial on record
    fall back to the oldest asset that has none."""

    __inherit__ = "RentalOrder"

    async def _fleet_assets_lost(self, line, units):
        Asset = get_model("Asset")
        detail = self.rental_units().get(line.id) or {}
        lost_lots = [unit[0] for unit in detail.get("lost") or []]
        chosen = []
        if lost_lots:
            chosen = await Asset.filter(
                rental_variant=line.product_variant_id,
                company=self.company_id,
                state="Running",
                rental_lot__in=lost_lots,
            ).order_by("acquisition_date ASC", "id ASC").all()
        if len(chosen) < units:
            # An asset linked to a serial still on the shelf or with another customer is
            # that unit, not this one — only an asset with no serial can stand in.
            chosen += await Asset.filter(
                rental_variant=line.product_variant_id,
                company=self.company_id,
                state="Running",
                rental_lot__isnull=True,
            ).order_by("acquisition_date ASC", "id ASC").limit(units - len(chosen)).all()
        return chosen[:units]
