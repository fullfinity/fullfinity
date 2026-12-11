# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.middleware import get_param


class ProduceWizardQuality(Model):
    """Final gate at MO completion: ``ProduceWizard.action_produce`` is the real
    MO-completion seam (it sets the MO to Done). Block producing while any mandatory Block
    quality check for the order's work orders is still unresolved/failed and not overridden —
    the in-process gate on the work order opens the inspection wizard; this is the backstop so
    the order can't be closed around it."""

    __inherit__ = "ProduceWizard"

    async def action_produce(self):
        if await get_model("Configuration").get_config("mrp_use_quality"):
            await self.fetch_related("manufacturing_order")
            mo = self.manufacturing_order
            if mo:
                blocked = await self._blocking_quality_checks(mo)
                if blocked:
                    raise UserError(await self._blocking_quality_message(blocked))
        return await super().action_produce()

    async def _blocking_quality_checks(cls, mo):
        """Every mandatory Block check on the order that still stands in the way."""
        QC = get_model("QualityCheck")
        return (
            await QC.filter(
                manufacturing_order=mo.id,
                is_mandatory=True,
                overridden=False,
                gate_policy="Block",
                state__in=["To Do", "Fail"],
            )
            .order_by("work_order ASC", "id ASC")
            .all()
        )

    async def _blocking_quality_message(cls, checks):
        """Name the checks and, crucially, WHERE they are. The gate is order-wide while an
        operator only ever sees one station, so "checks have not passed" with no location
        sends them hunting: say which check, on which work order, at which work center."""
        lines = []
        for check in checks:
            await check.fetch_related("control_point", "work_order")
            title = check.control_point.name if check.control_point else check.name
            wo = check.work_order
            if wo:
                await wo.fetch_related("work_center")
                where = (
                    t("{work_order} at {work_center}", work_order=wo.name, work_center=wo.work_center.name)
                    if wo.work_center
                    else wo.name
                )
                lines.append(f"• {title} — {where}")
            else:
                lines.append(f"• {title}")
        return t(
            "Mandatory quality checks for this order have not passed:\n\n{checks}\n\n"
            "Complete each inspection from its work order (or override it) before producing.",
            checks=summarize_list(lines, limit=5, separator="\n"),
        )
