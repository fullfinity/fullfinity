# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q


class EmployeeFleetHrLink(Model):
    """The employee form's Vehicles button: how many this employee has, and the list of them."""

    __inherit__ = "Employee"

    fleet_vehicles = OneToMany("Equipment", related_name="driver_employee", description="Vehicles")
    fleet_vehicle_count = Integer(
        default=0,
        store=False,
        aggregate=Count("fleet_vehicles", filter=Q(is_vehicle=True)),
        description="Vehicles",
    )

    async def action_view_fleet_vehicles(self):
        """Open this employee's vehicles."""
        return await get_action(
            identifier="fleet_vehicle_action",
            global_filter=f"Q(driver_employee__id={self.id})",
            ctx={"default_driver_employee": self.id},
        )
