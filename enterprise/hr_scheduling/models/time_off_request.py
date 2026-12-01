# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class TimeOffRequestScheduling(Model):
    """Time off decides whether a shift clashes, so a change to it re-flags the shifts.

    A shift's stored `has_conflict` is recomputed when the SHIFT changes, and when an
    availability rule is approved or declined — but time off approved after the week was
    planned left the shifts it covers unflagged: the board shaded the day as away while
    "Conflicts only" found nothing to fix.
    """

    __inherit__ = "TimeOffRequest"

    # What `WorkShift._would_conflict` reads from a request.
    _SHIFT_CONFLICT_FIELDS = frozenset({"state", "employee", "date_from", "date_to"})

    async def create(cls, records):
        result = await super().create(records)
        approved = [r.employee_id for r in result if r.state == "Approved"]
        if approved:
            await get_model("WorkShift")._resync_conflicts(approved)
        return result

    async def update(cls, records, **vals):
        before = [r.employee_id for r in records]
        result = await super().update(records, **vals)
        if cls._SHIFT_CONFLICT_FIELDS & set(vals):
            await get_model("WorkShift")._resync_conflicts(before + [r.employee_id for r in records])
        return result

    async def delete(cls, records):
        employees = [r.employee_id for r in records if r.state == "Approved"]
        result = await super().delete(records)
        await get_model("WorkShift")._resync_conflicts(employees)
        return result
