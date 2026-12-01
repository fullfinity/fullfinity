# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.periods import compared


class AutomationOverview(Model):
    """Automation Analytics — a transient overview model rendered by a standard Dashboard-style
    Form view (Card KPIs + a participant BarChart + a CompactList by-automation), the same
    pattern as InventoryOverview. Enterprise-gated with the rest of the marketing module.

    Enrolled is activity, so it is for the chosen period and compared with the period before.
    The rest is the state of things now: the automations, who is still running, and the share
    of everyone enrolled who has completed (a rate over a recent period's enrolments would
    always read lower than the period before, which has had longer to finish)."""

    _verbose_name = "Automation Analytics"
    _transient = True
    _compared_figures = ("enrolled",)

    automations = Integer(description="Automations", store=False)
    enrolled = Integer(description="Enrolled", store=False, hint="Records enrolled in an automation in the period.")
    running = Integer(description="Running", store=False)
    completion_rate = Float(description="Completion Rate", store=False)

    participants_by_state = JSON(description="Participants by State", store=False)
    by_automation = JSON(description="By Automation", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        data = await get_model("Automation").stats_data()
        totals = data["totals"]
        defaults.update({
            "automations": totals["automation_count"],
            "running": totals["running"],
            "completion_rate": totals["completion_rate"],
            "participants_by_state": [
                {"state": "Running", "Count": totals["running"]},
                {"state": "Completed", "Count": totals["completed"]},
            ],
            "by_automation": [
                {
                    "id": a["id"],
                    "name": a["name"],
                    "enrolled": a["enrolled"],
                    "running": a["running"],
                    "completed": a["completed"],
                    "completion_rate": a["completion_rate"],
                }
                for a in data["automations"]
            ],
        })
        defaults.update(await cls._figures_for(defaults.get("period") or cls._default_period))
        return defaults

    @Model.ui_effect("period")
    async def on_period_change(self):
        for key, value in (await self._figures_for(self.period or self._default_period)).items():
            setattr(self, key, value)

    async def _figures_for(cls, period):
        """Enrolments in `period` and in the period before."""
        Participant = get_model("AutomationParticipant")

        async def figures(window):
            enrolled_in = Q(enrolled_at__gte=window.start) & Q(enrolled_at__lt=window.end)
            return {"enrolled": await Participant.filter(enrolled_in).count()}

        return await compared(period, figures)

    async def action_open_automation(self, item_id=None, **kwargs):
        """Open the automation behind a row of the overview lists."""
        if not item_id:
            raise UserError("No automation specified.")
        return await get_action(identifier="automation_action", model="Automation", record_id=item_id)

    async def action_view_automations(self):
        return await get_action(identifier="automation_action")
