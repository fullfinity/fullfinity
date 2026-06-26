import datetime
from fullfinity.engine.base import *


async def _recompute_lead_activity_status(lead_ids):
    """Recompute activity_status for a set of CrmLead IDs."""
    if not lead_ids:
        return
    CrmLead = get_model("CrmLead")
    Activity = get_model("Activity")
    today = datetime.date.today()

    for lead_id in lead_ids:
        # Get all pending (not done) activities for this lead
        activities = await Activity.filter(model="CrmLead", record=lead_id, done=False).all()

        if not activities:
            status = "None"
        else:
            # Find the earliest deadline
            earliest = min(a.deadline for a in activities if a.deadline)
            if earliest < today:
                status = "Overdue"
            elif earliest == today:
                status = "Today"
            else:
                status = "Planned"

        await CrmLead.filter(id=lead_id).update(activity_status=status)


def _extract_lead_ids(records):
    """Extract CrmLead record IDs from a list of Activity instances/dicts."""
    lead_ids = set()
    for r in records:
        if isinstance(r, dict):
            if r.get("model") == "CrmLead" and r.get("record"):
                lead_ids.add(r["record"])
        else:
            if r.model == "CrmLead" and r.record:
                lead_ids.add(r.record)
    return lead_ids


class ActivityCrm(Model):
    """Extends Activity to keep CrmLead.activity_status in sync."""

    __inherit__ = "Activity"

    async def create(cls, records):
        result = await super().create(records)
        lead_ids = _extract_lead_ids(result)
        await _recompute_lead_activity_status(lead_ids)
        return result

    async def update(cls, records, **vals):
        # Collect affected leads before update (in case model/record changes)
        lead_ids_before = _extract_lead_ids(records)
        result = await super().update(records, **vals)
        # Collect affected leads after update
        lead_ids_after = _extract_lead_ids(records)
        await _recompute_lead_activity_status(lead_ids_before | lead_ids_after)
        return result

    async def delete(cls, records):
        # Collect affected leads before delete
        lead_ids = _extract_lead_ids(records)
        result = await super().delete(records)
        await _recompute_lead_activity_status(lead_ids)
        return result
