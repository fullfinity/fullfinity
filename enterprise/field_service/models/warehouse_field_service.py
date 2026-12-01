# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class WarehouseFieldService(Model):
    """Extends Warehouse with a virtual Field Service location.

    Spare parts installed at a customer site leave sellable stock and are consumed into
    this location (a Production-type virtual location), exactly as manufacturing consumes
    components. Salvaged parts pulled off site and returned to stock move the other way.
    """

    __inherit__ = "Warehouse"

    location_field_service = ManyToOne(
        "Location",
        related_name="warehouses_as_field_service",
        description="Field Service Location",
        on_delete="SET NULL",
        filter="Q(location_type='Production')",
        hint="Virtual location parts are consumed into when installed on a job.",
    )

    async def create(cls, records):
        result = await super().create(records)
        for warehouse in result:
            await warehouse.ensure_field_service_location()
        return result

    async def ensure_field_service_location(self):
        """Create the Field Service consumption location if this warehouse lacks one.

        Called on warehouse creation and lazily by the field-service flow, so
        warehouses that predate the module get their location on first use.
        """
        await self.fetch_related("location_field_service", "location_root")
        if self.location_field_service:
            return self.location_field_service

        Location = get_model("Location")
        if not self.location_root:
            return None

        loc = await Location.create(
            name="Field Service",
            warehouse=self,
            parent=self.location_root,
            location_type="Production",
        )
        await self.update(location_field_service=loc)
        return loc
