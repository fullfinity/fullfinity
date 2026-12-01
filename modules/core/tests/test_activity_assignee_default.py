# SPDX-License-Identifier: Apache-2.0
"""A new activity is assigned to whoever schedules it unless they pick someone else.

The Assignee is required, and it used to start blank — so every New Activity began with a
required field the user nearly always filled with their own name.

Run: ./fullfinity-server -c config.yaml test --module core -k test_activity_assignee_default
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestActivityAssigneeDefault(TestCase):
    async def test_the_new_activity_form_prefills_the_current_user_as_a_record(self):
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        instance = await get_model("Activity").new({})
        assignee = instance.assigned_to
        self.assertIsNotNone(assignee, "a new activity starts with no assignee")
        self.assertFalse(isinstance(assignee, int), "a bare id has no label for the picker")
        self.assertEqual(assignee.id, admin.id)
        self.assertTrue(assignee.name)

    async def test_create_without_an_assignee_assigns_the_creator(self):
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        activity_type = await get_model("ActivityType").filter().first()
        if activity_type is None:
            self.skipTest("no activity type is seeded")
        contact = (await get_model("Contact").create(name="Activity Host"))[0]
        activity = (await get_model("Activity").create(
            name="Call back", activity_type=activity_type.id, model="Contact", record=contact.id,
        ))[0]
        self.assertEqual(activity.assigned_to_id, admin.id)
