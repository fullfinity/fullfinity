# SPDX-License-Identifier: Apache-2.0
"""A live-chat ticket always gets exactly one owner.

Manual assignment is fine for an email queue someone triages later. For chat it isn't: the
ticket stays unowned, and because followers come from `assigned_user`, nobody is notified —
the visitor sits in a widget nobody knows about. So Chat falls back to Round-Robin on a Manual
team. One owner, not a team-wide broadcast: ten notified agents means two of them answer the
same visitor.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestChatAlwaysAssigned(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()

    async def _team(self, method, member_count=2):
        User = get_model("User")
        members = []
        for i in range(member_count):
            user = (await User.create(name=f"Agent {i}", email=f"a{i}-{uuid.uuid4().hex[:6]}@x.com"))[0]
            members.append(user)
        team = (await get_model("HelpdeskTeam").create(
            name=f"Queue-{uuid.uuid4().hex[:6]}",
            assignment_method=method,
            members=[["link", [m.id for m in members]]],
        ))[0]
        return team, members

    async def _ticket(self, team, channel):
        return (await get_model("HelpdeskTicket").create(name="Inbound", team=team, channel=channel))[0]

    async def test_chat_on_a_manual_team_is_still_assigned(self):
        team, members = await self._team("Manual")
        ticket = await self._ticket(team, "Chat")
        self.assertIn(ticket.assigned_user_id, [m.id for m in members])

    async def test_email_on_a_manual_team_stays_unassigned(self):
        """Manual still means manual everywhere else — this fallback is chat-only."""
        team, _members = await self._team("Manual")
        ticket = await self._ticket(team, "Email")
        self.assertIsNone(ticket.assigned_user_id)

    async def test_chat_gets_exactly_one_owner_and_rotates(self):
        """Round-robin, so a second chat goes to the other agent rather than piling on the first."""
        team, _members = await self._team("Manual")
        first = await self._ticket(team, "Chat")
        second = await self._ticket(team, "Chat")
        self.assertIsNotNone(first.assigned_user_id)
        self.assertIsNotNone(second.assigned_user_id)
        self.assertNotEqual(first.assigned_user_id, second.assigned_user_id)

    async def test_configured_policy_is_not_overridden(self):
        """A team that chose Balanced keeps Balanced for chat — the fallback only rescues Manual."""
        team, members = await self._team("Balanced")
        ticket = await self._ticket(team, "Chat")
        self.assertIn(ticket.assigned_user_id, [m.id for m in members])

    async def test_manual_team_with_no_members_stays_unassigned(self):
        team, _members = await self._team("Manual", member_count=0)
        ticket = await self._ticket(team, "Chat")
        self.assertIsNone(ticket.assigned_user_id)

    async def test_chat_prefers_an_online_agent(self):
        """Presence gates the chat rotation — an offline agent is skipped even if it's their turn."""
        from fullfinity.engine.websocket import mark_online
        from fullfinity.engine.context import env_ctx

        team, members = await self._team("Manual")
        offline, online = members[0], members[1]
        await mark_online(online.id, env_ctx.get().db_name)

        ticket = await self._ticket(team, "Chat")
        self.assertEqual(ticket.assigned_user_id, online.id)
        self.assertNotEqual(ticket.assigned_user_id, offline.id)

    async def test_chat_still_gets_an_owner_when_nobody_is_online(self):
        """Better an idle owner (reachable by email) than no owner (notifies nobody)."""
        team, members = await self._team("Manual")
        ticket = await self._ticket(team, "Chat")
        self.assertIn(ticket.assigned_user_id, [m.id for m in members])

    async def test_email_ignores_presence(self):
        """A queue doesn't care who's at their desk — presence gates the real-time channel only."""
        team, members = await self._team("Round-Robin")
        ticket = await self._ticket(team, "Email")
        self.assertIn(ticket.assigned_user_id, [m.id for m in members])

    async def test_assignee_becomes_a_follower_so_they_are_notified(self):
        """The whole point: an owner exists, so `_follow_fields` gives the message an audience."""
        team, _members = await self._team("Manual")
        ticket = await self._ticket(team, "Chat")
        await ticket.fetch_related("followers", "assigned_user")
        assignee_contact = ticket.assigned_user.contact_id
        self.assertIn(assignee_contact, [c.id for c in (ticket.followers or [])])
