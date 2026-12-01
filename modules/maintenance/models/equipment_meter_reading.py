# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class EquipmentMeterReading(Model):
    """A dated usage reading for an equipment's meter (runtime hours, odometer, cycle
    count, ...). The latest reading drives meter-based preventive maintenance and is
    denormalised onto `Equipment.meter_reading` for quick display."""

    _verbose_name = "Equipment Meter Reading"
    _order_by = ["date DESC", "id DESC"]

    equipment = ManyToOne(
        "Equipment",
        related_name="meter_readings",
        required=True,
        description="Equipment",
        on_delete="CASCADE",
        searchable=True,
    )
    date = Date(default=lambda self: company_today(), required=True, description="Reading Date")
    value = Float(default=0.0, required=True, description="Meter Value")
    async def get_display_name(self):
        # No name of its own — identify by equipment and reading value.
        for record in self:
            await record.fetch_related("equipment")
            equipment = record.equipment.name if record.equipment else ""
            reading = f"{record.value:g}" if record.value is not None else ""
            record.display_name = ": ".join(p for p in (equipment, reading) if p) or str(record.id)

    user = ManyToOne(
        "User",
        related_name="meter_readings",
        description="Recorded By",
        on_delete="SET NULL",
        default=lambda self: self._default_user(),
        filter="Q(groups__identifier='core_internal')",
    )

    def _default_user(self):
        env = env_ctx.get()
        return env.user.id if env and env.user else None

    async def create(cls, records):
        result = await super().create(records)
        for reading in result:
            await reading._sync_equipment_meter()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "value" in vals or "date" in vals:
            for reading in records:
                await reading._sync_equipment_meter()
        return result

    async def delete(cls, records):
        equipment_ids = []
        for reading in records:
            if reading.equipment_id:
                equipment_ids.append(reading.equipment_id)
        result = await super().delete(records)
        # Re-derive the current meter from the surviving readings.
        Equipment = get_model("Equipment")
        for eid in set(equipment_ids):
            equipment = await Equipment.filter(id=eid).first()
            if equipment:
                await equipment._resync_meter_from_log()
        return result

    async def _sync_equipment_meter(self):
        """Push the latest reading onto the equipment's denormalised current meter."""
        await self.fetch_related("equipment")
        if self.equipment:
            await self.equipment._resync_meter_from_log()
