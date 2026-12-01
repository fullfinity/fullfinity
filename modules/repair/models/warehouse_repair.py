# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WarehouseRepair(Model):
    """Extends Warehouse with a virtual Repairs location.

    Spare parts installed during a repair leave sellable stock and are consumed into
    this location (a Production-type virtual location), exactly as manufacturing
    consumes components into its Production location. Salvaged parts that are pulled
    out of the item and put back into stock move the other way.
    """

    __inherit__ = "Warehouse"

    location_repair = ManyToOne(
        "Location",
        related_name="warehouses_as_repair",
        description="Repair Location",
        on_delete="SET NULL",
        filter="Q(location_type='Production')",
        hint="Virtual location parts are consumed into during a repair.",
    )

    async def create(cls, records):
        result = await super().create(records)
        for warehouse in result:
            await warehouse.ensure_repair_location()
        return result

    async def ensure_repair_location(self):
        """Create the Repairs consumption location if this warehouse lacks one.

        Called on warehouse creation and lazily by the repair flow, so warehouses
        that predate the module get their location on first use.
        """
        await self.fetch_related("location_repair", "location_root")
        if self.location_repair:
            return self.location_repair

        Location = get_model("Location")
        if not self.location_root:
            return None

        repair_loc = await Location.create(
            name="Repairs",
            warehouse=self,
            parent=self.location_root,
            location_type="Production",
        )
        await self.update(location_repair=repair_loc)
        return repair_loc
