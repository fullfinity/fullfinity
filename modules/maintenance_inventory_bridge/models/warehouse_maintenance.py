# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WarehouseMaintenance(Model):
    """Extends Warehouse with a virtual Maintenance location.

    Spare parts fitted to equipment leave sellable stock and are consumed into this
    location (a Production-type virtual location), exactly as manufacturing consumes
    components. Returned parts (a reopened request) move the other way.
    """

    __inherit__ = "Warehouse"

    location_maintenance = ManyToOne(
        "Location",
        related_name="warehouses_as_maintenance",
        description="Maintenance Location",
        on_delete="SET NULL",
        filter="Q(location_type='Production')",
        hint="Virtual location parts are consumed into when fitted to equipment.",
    )

    async def create(cls, records):
        result = await super().create(records)
        for warehouse in result:
            await warehouse.ensure_maintenance_location()
        return result

    async def ensure_maintenance_location(self):
        """Create the Maintenance consumption location if this warehouse lacks one.

        Called on warehouse creation and lazily by the parts flow, so warehouses that
        predate the module get their location on first use.
        """
        await self.fetch_related("location_maintenance", "location_root")
        if self.location_maintenance:
            return self.location_maintenance

        Location = get_model("Location")
        if not self.location_root:
            return None

        loc = await Location.create(
            name="Maintenance",
            warehouse=self,
            parent=self.location_root,
            location_type="Production",
        )
        await self.update(location_maintenance=loc)
        return loc
