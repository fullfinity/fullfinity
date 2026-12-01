# SPDX-License-Identifier: Apache-2.0
from datetime import datetime, time, timedelta, timezone

from fullfinity.engine.base import *


class ActivityTypeMeetings(Model):
    """Adds the "Meeting" follow-through — owned by this app, which is what can actually
    schedule one. Core declares only the action it can perform itself (attaching a file),
    so before this the value existed with nothing behind it: an activity that said
    "Meeting" offered the assignee no way to book one.
    """

    __inherit__ = "ActivityType"

    _selection_add = {"action_type": ["Meeting"]}
    # Uninstalling the app takes the capability with it, so a type still pointing at it
    # falls back to an ordinary activity rather than stranding on a dead action.
    _selection_ondelete = {"action_type": {"Meeting": "None"}}


class ActivityMeetings(Model):
    """Scheduling the meeting an activity asks for."""

    __inherit__ = "Activity"

    @Model.client_callable
    async def action_type_action(self):
        """Book the meeting this activity is asking for, and open it.

        Drafts a real Meeting from what the activity already knows — its title, its due
        date, the person carrying it — and hands it over to be adjusted (time, attendees,
        location) rather than asking for all of that up front just to get started. The
        activity is completed by the booking, because that is what completes it.

        Anything that isn't a Meeting activity goes back to core, which reports that
        nothing implements it.
        """
        await self.fetch_related("activity_type", "assigned_to")
        if not self.activity_type or self.activity_type.action_type != "Meeting":
            return await super().action_type_action()

        meeting = await get_model("Meeting").create(**await self._meeting_vals())
        await self.action_done()
        return {
            "type": "window_action",
            "identifier": "meeting_action",
            "active_id": meeting[0].id,
            "record_id": meeting[0].id,
        }

    async def _meeting_vals(self):
        """The meeting this activity books, as create values.

        The extension point for apps whose records a meeting belongs to: an app that links
        meetings to its own records (a CRM deal) adds that link here, from the activity's
        `model`/`record`, so the booked meeting is counted where the activity was scheduled.
        """
        # The due date is a date, a meeting is a moment: start it at 9:00 on the day it is
        # due, for the hour every other new meeting defaults to. A time nobody chose is a
        # time the person will change — which is exactly why this opens the meeting rather
        # than just saving it.
        start = datetime.combine(self.deadline, time(9, 0)).replace(tzinfo=timezone.utc)
        return {
            "name": self.name,
            "description": self.description,
            "start_time": start,
            "end_time": start + timedelta(hours=1),
            "organizer": self.assigned_to,
        }
