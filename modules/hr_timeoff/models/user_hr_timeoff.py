# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class UserHrTimeOff(Model):
    """Subtract approved time off from a staff member's working time.

    hr makes the calendar employment-aware (schedule + holidays from the Employee record)
    and leaves a hook for the one thing it cannot know about: whether this business tracks
    time off at all. Time Off is a separate app browsed from Apps, so hr naming
    ``TimeOffRequest`` directly meant an HR install without it raised on every calendar
    shading and availability lookup. This module has the model, so this is where the
    lookup belongs.

    Both hr callers clip the returned ranges to their own window — they disagree on
    whether the window's final day counts — so this returns them unclipped.
    """

    __inherit__ = "User"

    async def _approved_time_off_ranges(cls, employee, date_from, date_to):
        leaves = await get_model("TimeOffRequest").filter(
            employee=employee.id, state="Approved", date_from__lte=date_to, date_to__gte=date_from
        ).all()
        return [(lv.date_from, lv.date_to) for lv in leaves]
