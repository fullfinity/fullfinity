# SPDX-License-Identifier: Apache-2.0
"""
The "Meeting" activity action.

`ActivityType.action_type` is a follow-through offered to whoever carries the activity.
Core declares only the one it can perform itself; this app contributes "Meeting" and is
what actually books it, so these tests pin both halves: the value is available at all, and
running it produces a real meeting and completes the activity.

Run with:
    ./fullfinity-server -c config.yaml test --module meetings -k test_activity_action
"""

import datetime

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.testing import TestCase


class TestActivityMeetingAction(TestCase):
    async def _activity(self, type_identifier):
        Activity = get_model("Activity")
        ActivityType = get_model("ActivityType")
        activity_type = await ActivityType.filter(identifier=type_identifier).first()
        user = await self.ensure_admin_user()
        return await Activity.create(
            name="Discuss the renewal",
            description="Agenda in the notes",
            activity_type=activity_type,
            deadline=datetime.date(2026, 9, 3),
            assigned_to=user,
            model="Contact",
            record=1,
        )

    async def test_meeting_type_carries_the_action(self):
        """Installing this app is what gives the seeded Meeting type its action."""
        ActivityType = get_model("ActivityType")
        meeting_type = await ActivityType.filter(identifier="activity_meeting").first()
        self.assertEqual(meeting_type.action_type, "Meeting")

    async def test_books_the_meeting_and_completes_the_activity(self):
        activity = await self._activity("activity_meeting")

        result = await activity[0].action_type_action()

        self.assertEqual(result["type"], "window_action")
        meeting = await get_model("Meeting").filter(id=result["record_id"]).first()
        self.assertIsNotNone(meeting)
        # Drafted from what the activity already knew.
        self.assertEqual(meeting.name, "Discuss the renewal")
        self.assertEqual(meeting.start_time.date(), datetime.date(2026, 9, 3))
        self.assertEqual(meeting.end_time - meeting.start_time, datetime.timedelta(hours=1))
        # Booking it is what completes the activity.
        done = await get_model("Activity").filter(id=activity[0].id).first()
        self.assertTrue(done.done)

    async def test_a_type_with_no_action_says_so(self):
        """A plain type has no follow-through — core reports that rather than doing
        something arbitrary."""
        activity = await self._activity("activity_call")

        with self.assertRaises(UserError):
            await activity[0].action_type_action()
