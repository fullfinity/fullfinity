# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationMaintenance(Model):
    """Maintenance settings, added to the base Configuration."""

    __inherit__ = "Configuration"

    maintenance_default_team = ManyToOne(
        "MaintenanceTeam",
        related_name="config_default_team",
        description="Default Team",
        on_delete="SET NULL",
        hint="Team applied to equipment or a request created without one.",
        groups=["maintenance_manager_group"],
        # A RESOLVER: blank means the team this module ships, so a fresh database routes
        # new equipment and requests somewhere, and clearing the picker goes back to it.
        default=lambda self: self._resolve_default_maintenance_team(),
    )

    async def _resolve_default_maintenance_team(self):
        """The Maintenance team shipped in `data/` — by its identifier, never "the first team"."""
        return await get_model("MaintenanceTeam").filter(identifier="maintenance_team_default").first()
    maintenance_preventive_lead_days = Integer(
        default=7,
        description="Preventive Lead Time (days)",
        hint="Default number of days before a preventive service is due that its request is generated.",
        groups=["maintenance_manager_group"],
    )
    maintenance_meter_tracking = Boolean(
        default=True,
        description="Meter-based Maintenance",
        hint="Track equipment usage meters and allow meter-based preventive plans.",
        groups=["maintenance_manager_group"],
    )

    # Install-on-toggle switch: declaring installs_app is all that's needed — the base
    # Configuration mirrors the switch from real install state on load and installs the
    # maintenance_inventory_bridge module (and its Inventory dependency) on save. No
    # override here.
    maintenance_track_parts = Boolean(
        installs_app="maintenance_inventory_bridge",
        description="Spare Parts",
        hint="Record spare parts consumed on a maintenance request and draw them from Inventory stock when the job closes.",
    )
    maintenance_workbench_app = Boolean(
        installs_app="maintenance_workbench",
        description="Workbench",
        hint="Offline technician app — work assigned requests from a phone on the plant floor (work timer, meter reading capture, notes, proof photos, stage sign-off) with no connection.",
    )
