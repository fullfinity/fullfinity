# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WorkOrderMaintenance(Model):
    """Wires the shop floor to maintenance: a work order cannot be started while its
    work center's machine is under an open breakdown, and an operator can raise a
    breakdown request straight from the work order."""

    __inherit__ = "WorkOrder"

    async def action_start(self):
        """Block starting the operation when the work center is under a breakdown."""
        await self.fetch_related("work_center")
        if self.work_center:
            blocking = await self._blocking_maintenance_request()
            if blocking:
                raise UserError(t(
                    "Work center '{center}' is under maintenance ('{request}'). "
                    "Resolve the breakdown before starting this operation.",
                    center=self.work_center.name, request=blocking.name,
                ))
        return await super().action_start()

    async def _blocking_maintenance_request(self):
        """The oldest open corrective request on any equipment of this work center.

        Elevated: it is a safety check the operation must pass whoever starts it, and the
        operator need not hold the Maintenance app — read as them, it refused to let anyone
        without it start (or report a breakdown on) a work order at all."""
        Request = get_model("MaintenanceRequest")
        Equipment = get_model("Equipment")
        with elevate():
            return await self._blocking_request_query(Request, Equipment)

    async def _blocking_request_query(self, Request, Equipment):
        equipment = await Equipment.filter(work_center=self.work_center).all()
        eq_ids = [e.id for e in equipment]
        if not eq_ids:
            return None
        return (
            await Request.filter(
                equipment__id__in=eq_ids,
                maintenance_type="Corrective",
                stage__is_done__eq=False,
            )
            .order_by("id ASC")
            .first()
        )

    async def action_report_breakdown(self):
        """Raise a corrective maintenance request for this operation's work center from
        the shop floor, linked to the work center's equipment."""
        await self.fetch_related("work_center", "manufacturing_order")
        if not self.work_center:
            raise UserError("This work order has no work center.")

        # Elevated: the operator reporting a breakdown need not hold the Maintenance app —
        # filing it with maintenance is the whole point of the button.
        Equipment = get_model("Equipment")
        with elevate():
            equipment = await Equipment.filter(work_center=self.work_center).order_by("id ASC").first()
        if not equipment:
            raise UserError(t(
                "No equipment is linked to work center '{center}'. "
                "Register the machine as equipment first.",
                center=self.work_center.name,
            ))

        mo_name = self.manufacturing_order.name if self.manufacturing_order else ""
        Request = get_model("MaintenanceRequest")
        with elevate():
            request = (
                await Request.create(
                    name=f"Breakdown: {self.name}",
                    equipment=equipment.id,
                    maintenance_type="Corrective",
                    priority="High",
                    description=f"Reported from work order '{self.name}' (MO {mo_name}).",
                    team=equipment.team_id,
                )
            )[0]
        if Request.probe_access("read"):
            return await get_action(model="MaintenanceRequest", record_id=request.id)
        return {
            "type": "notify",
            "color": "green",
            "message": t("Breakdown reported to maintenance as {request}.", request=request.name),
        }
