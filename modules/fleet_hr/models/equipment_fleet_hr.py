# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EquipmentFleetHr(Model):
    """Ties a vehicle to the employee who drives it. The base `driver` (a Contact)
    stays the single source of truth for custody UI; setting `driver_employee` keeps
    it in step by copying the employee's work contact across, so both the fleet view
    and HR see the same person."""

    __inherit__ = "Equipment"

    driver_employee = ManyToOne(
        "Employee",
        related_name="fleet_vehicles",
        on_delete="SET NULL",
        description="Driver (Employee)",
        hint="Company driver. Keeps the vehicle's Driver contact in sync.",
    )

    async def create(cls, records):
        result = await super().create(records)
        for record in result:
            await record._sync_driver_from_employee()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "driver_employee" in vals:
            for record in records:
                await record._sync_driver_from_employee()
        return result

    async def _sync_driver_from_employee(self):
        await self.fetch_related("driver_employee")
        if not self.driver_employee:
            return
        await self.driver_employee.fetch_related("work_contact")
        contact = self.driver_employee.work_contact
        if contact and self.driver_id != contact.id:
            await self.update(driver=contact.id)
