# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from datetime import date


class RentalOrderAsset(Model):
    """A unit lost on rent is a disposal of the fleet asset it was.

    Under an operating lease the rented unit stays on the lessor's books; if the customer
    never brings it back it is derecognized like any asset that is scrapped: the depreciation
    owed to date is posted, and the cost and accumulated depreciation come off the books,
    the remaining book value going to the loss on disposal. What the customer is charged for
    the loss is compensation — income on the rental invoice — and is not netted against it.
    """

    __inherit__ = "RentalOrder"

    async def _on_lost(self, lost_now):
        await super()._on_lost(lost_now)
        await self.fetch_related("lines")
        # Disposing of the asset is a trusted consequence of recording the loss — the rental
        # agent holds no accounting rights.
        with elevate():
            for line in self.lines or []:
                units = int(round(lost_now.get(line.id, 0.0)))
                if units <= 0 or not line.product_variant_id:
                    continue
                for asset in await self._fleet_assets_lost(line, units):
                    await asset.update(disposal_date=date.today(), sale_proceeds=0.0)
                    await asset.action_dispose()

    async def _fleet_assets_lost(self, line, units):
        """The running fleet assets that ``units`` units of ``line`` lost on rent were.

        Nothing here says which units the customer had, so the oldest go first — the ones
        longest in service. A bridge that knows the unit (its serial number) answers
        exactly."""
        return await get_model("Asset").filter(
            rental_variant=line.product_variant_id, company=self.company_id, state="Running"
        ).order_by("acquisition_date ASC", "id ASC").limit(units).all()
