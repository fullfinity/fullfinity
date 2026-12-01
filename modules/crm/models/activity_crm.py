# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ActivityCrm(Model):
    """What a lead's activities tell the lead: when it was last worked, and which meetings
    were booked for it."""

    __inherit__ = "Activity"

    async def update(cls, records, **vals):
        """Completing an activity on a lead is the lead being worked — stamp its Last
        Activity, which the lead score's recent-activity half reads.

        Elevated: the stamp is system-maintained (readonly on the lead) and belongs to the
        activity's completion, which its assignee may do without write access to the lead.
        """
        result = await super().update(records, **vals)
        if vals.get("done"):
            lead_ids = sorted({a.record for a in records if a.model == "CrmLead" and a.record})
            if lead_ids:
                with elevate():
                    await (
                        get_model("CrmLead")
                        .filter(id__in=lead_ids)
                        .include_archived()
                        .update(date_action_last=utc_now())
                    )
        return result

    async def _meeting_vals(self):
        """A meeting booked from a lead's activity belongs to that lead — so it counts on
        the deal's Meetings button and in its score."""
        vals = await super()._meeting_vals()
        if self.model == "CrmLead" and self.record:
            vals["lead"] = self.record
        return vals
