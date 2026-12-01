# SPDX-License-Identifier: Apache-2.0
"""
Record-rule enforcement for Meeting.

Policy (see security/security.yaml):
- A meeting is READABLE by its organizer or any attendee (a User linked to an
  attendee Contact via Contact.user).
- A meeting is EDITABLE / DELETABLE only by its organizer.
- Managers (meetings_manager) govern every meeting.

Each check runs de-elevated (ACL + record rules ON) as the real user, exactly as
the API runs it. Fixtures are staged elevated in each test, then `_as(user)`
drops elevation for the assertions.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module meetings -k test_meeting_access
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import AccessError, get_model
from fullfinity.engine.context import elevate_ctx


class TestMeetingRecordRules(TestCase):
    async def _company(self):
        return await get_model("Company").filter().first()

    async def _make_user(self, name, email, group_identifier):
        """Create an activated user in `group_identifier` (auto-links a Contact)."""
        User = get_model("User")
        Group = get_model("Group")
        company = await self._company()
        user = (
            await User.create(
                name=name, email=email, state="Activated", default_company=company
            )
        )[0]
        group = await Group.filter(identifier__eq=group_identifier).first()
        await user.update(groups=[["link", group.id]])
        return user

    async def _make_meeting(self, organizer, attendee_contact_ids):
        Meeting = get_model("Meeting")
        company = await self._company()
        start = datetime(2026, 8, 1, 10, 0, 0, tzinfo=timezone.utc)
        return (
            await Meeting.create(
                name="Sprint Planning",
                organizer=organizer,
                company=company,
                start_time=start,
                end_time=start + timedelta(hours=1),
                attendees=[["link", cid] for cid in attendee_contact_ids],
            )
        )[0]

    @asynccontextmanager
    async def _as(self, user):
        """Run the enclosed block as `user` with access control enforced."""
        env = type(self).env
        orig_user, orig_user_id = env._user, env.user_id
        orig_cids = env.active_company_ids
        env.user = user  # sets both _user and user_id
        cid = env.default_company_id
        env.active_company_ids = [cid] if cid else []
        # Reflect this user's groups/rules in the permission registry.
        await env.build_caches(only_user_registry=True)
        token = elevate_ctx.set(False)
        try:
            yield
        finally:
            elevate_ctx.reset(token)
            # Restore BOTH _user and user_id — leaving user_id set would stamp the
            # next test's created_by with this (rolled-back) user id.
            env._user, env.user_id = orig_user, orig_user_id
            env.active_company_ids = orig_cids

    async def test_organizer_can_read_edit_and_delete(self):
        Meeting = get_model("Meeting")
        organizer = await self._make_user("Org O", "org_o@mtg.test", "meetings_user")
        meeting = await self._make_meeting(organizer, [])

        async with self._as(organizer):
            # read
            self.assertIsNotNone(await Meeting.filter(id=meeting.id).first())
            # edit
            await meeting.update(name="Sprint Planning (edited)")
            self.assertEqual(
                (await Meeting.filter(id=meeting.id).first()).name,
                "Sprint Planning (edited)",
            )
            # delete
            await meeting.delete()
            self.assertIsNone(await Meeting.filter(id=meeting.id).first())

    async def test_attendee_can_read_but_not_edit_or_delete(self):
        Meeting = get_model("Meeting")
        organizer = await self._make_user("Org A", "org_a@mtg.test", "meetings_user")
        attendee = await self._make_user("Att A", "att_a@mtg.test", "meetings_user")
        meeting = await self._make_meeting(organizer, [attendee.contact_id])

        async with self._as(attendee):
            # can read (is an attendee)
            self.assertIsNotNone(await Meeting.filter(id=meeting.id).first())
            # cannot edit
            with self.assertRaises(AccessError):
                await meeting.update(name="hijacked")
            # cannot delete
            with self.assertRaises(AccessError):
                await meeting.delete()

        # The edit did not take effect.
        self.assertEqual(
            (await Meeting.filter(id=meeting.id).first()).name, "Sprint Planning"
        )

    async def test_non_participant_cannot_read_or_edit(self):
        Meeting = get_model("Meeting")
        organizer = await self._make_user("Org N", "org_n@mtg.test", "meetings_user")
        outsider = await self._make_user("Out N", "out_n@mtg.test", "meetings_user")
        meeting = await self._make_meeting(organizer, [])

        async with self._as(outsider):
            # not organizer, not attendee -> filtered out of reads
            self.assertIsNone(await Meeting.filter(id=meeting.id).first())
            self.assertEqual(await Meeting.filter().count(), 0)
            # and cannot edit the record it can't see
            with self.assertRaises(AccessError):
                await meeting.update(name="hijacked")

    async def test_manager_governs_any_meeting(self):
        Meeting = get_model("Meeting")
        organizer = await self._make_user("Org M", "org_m@mtg.test", "meetings_user")
        manager = await self._make_user("Mgr M", "mgr_m@mtg.test", "meetings_manager")
        meeting = await self._make_meeting(organizer, [])

        async with self._as(manager):
            # reads any meeting, even without being organizer/attendee
            self.assertIsNotNone(await Meeting.filter(id=meeting.id).first())
            # edits any
            await meeting.update(name="Rescheduled by manager")
            self.assertEqual(
                (await Meeting.filter(id=meeting.id).first()).name,
                "Rescheduled by manager",
            )
            # deletes any
            await meeting.delete()
            self.assertIsNone(await Meeting.filter(id=meeting.id).first())
