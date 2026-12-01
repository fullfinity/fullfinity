# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WorkCenterMaintenance(Model):
    """Surfaces maintenance status on a work center: whether any of its equipment has
    an open breakdown, and a count for the smart button. Both derive from the linked
    Equipment's open corrective requests."""

    __inherit__ = "WorkCenter"

    open_maintenance_count = Integer(
        default=0,
        description="Open Maintenance",
        calculate="compute_maintenance_flags",
        store=False,
    )
    under_maintenance = Boolean(
        default=False,
        description="Under Maintenance",
        calculate="compute_maintenance_flags",
        store=False,
        hint="True while any linked equipment has an open corrective (breakdown) request.",
    )

    @Model.calculate()
    async def compute_maintenance_flags(self):
        Request = get_model("MaintenanceRequest")
        Equipment = get_model("Equipment")
        for record in self:
            if not record.id:
                record.open_maintenance_count = 0
                record.under_maintenance = False
                continue
            equipment = await Equipment.filter(work_center=record).all()
            eq_ids = [e.id for e in equipment]
            if not eq_ids:
                record.open_maintenance_count = 0
                record.under_maintenance = False
                continue
            count = await Request.filter(
                equipment__id__in=eq_ids,
                maintenance_type="Corrective",
                stage__is_done__eq=False,
            ).count()
            record.open_maintenance_count = count
            record.under_maintenance = count > 0

    async def action_view_maintenance(self):
        """Open the maintenance requests raised against this work center's equipment."""
        return await get_action(
            identifier="maintenance_request_action",
            global_filter=f"Q(equipment__work_center__eq={self.id})",
        )
