# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationFleet(Model):
    """Fleet settings, added to the base Configuration."""

    __inherit__ = "Configuration"

    fleet_distance_unit = Selection(
        choices=["km", "mi"],
        default="km",
        description="Distance Unit",
        groups=["fleet_manager_group"],
    )
    fleet_fuel_unit = Selection(
        choices=["Liters", "Gallons", "kWh"],
        default="Liters",
        description="Default Fuel Unit",
        groups=["fleet_manager_group"],
    )
    fleet_renewal_lead_days = Integer(
        default=30,
        description="Renewal Lead Time (days)",
        hint="How far ahead of a contract expiry the renewal reminder fires.",
        company_scoped=True, groups=["fleet_manager_group"],
    )
    fleet_autolog_odometer = Boolean(
        default=True,
        description="Auto-log Odometer from Fuel",
        hint="Record an odometer meter reading whenever a fuel entry carries one.",
        groups=["fleet_manager_group"],
    )
