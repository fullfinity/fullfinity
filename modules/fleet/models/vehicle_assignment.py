# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *


class VehicleAssignment(Model):
    """A driver's custody of a vehicle over a date range. The most recent open
    assignment sets the vehicle's current `driver`, giving a full custody history
    without overwriting who had it before."""

    _verbose_name = "Vehicle Assignment"
    _order_by = ["start_date DESC", "id DESC"]

    vehicle = ManyToOne(
        "Equipment",
        related_name="assignments",
        required=True,
        on_delete="CASCADE",
        description="Vehicle",
        searchable=True,
    )
    driver = ManyToOne(
        "Contact",
        related_name="vehicle_assignments",
        required=True,
        on_delete="RESTRICT",
        description="Driver",
        filter="Q(entity_type='Person')",
        searchable=True,
    )
    start_date = Date(default=lambda self: company_today(), required=True, description="From")
    end_date = Date(description="To", hint="Leave empty while the driver still holds the vehicle.")
    note = Text(description="Notes")

    async def get_display_name(self):
        # No name of its own — identify by vehicle and driver.
        for record in self:
            await record.fetch_related("vehicle", "driver")
            vehicle_name = record.vehicle.name if record.vehicle else ""
            driver_name = record.driver.name if record.driver else ""
            record.display_name = " - ".join(p for p in (vehicle_name, driver_name) if p) or str(record.id)

    async def create(cls, records):
        result = await super().create(records)
        for assignment in result:
            await assignment._resync_current_driver()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "driver" in vals or "start_date" in vals or "end_date" in vals:
            for assignment in records:
                await assignment._resync_current_driver()
        return result

    async def delete(cls, records):
        vehicle_ids = [a.vehicle_id for a in records if a.vehicle_id]
        result = await super().delete(records)
        Equipment = get_model("Equipment")
        for vid in set(vehicle_ids):
            vehicle = await Equipment.filter(id=vid).first()
            if vehicle:
                await cls._resync_driver_for(vehicle)
        return result

    async def _resync_current_driver(self):
        await self.fetch_related("vehicle")
        if self.vehicle:
            await self._resync_driver_for(self.vehicle)

    async def _resync_driver_for(cls, vehicle):
        """Set the vehicle's current driver to the latest open (no end date)
        assignment, or clear it when none is open."""
        Assignment = get_model("VehicleAssignment")
        current = (
            await Assignment.filter(vehicle=vehicle, end_date__isnull=True)
            .order_by("start_date DESC", "id DESC")
            .first()
        )
        new_driver_id = current.driver_id if current else None
        if vehicle.driver_id != new_driver_id:
            await vehicle.update(driver=new_driver_id)
