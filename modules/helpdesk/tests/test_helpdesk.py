"""
Helpdesk Phase 1 — backend core tests.

Covers: default-stage on create, the four assignment methods, close/reopen
stamping closed_at, merge, chatter opt-in, and the team-isolation record-rule
Q-expression (enforcement itself runs in the request path; here we validate the
expression scopes correctly, as in hr_leave's TestRecordRuleScoping).
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.Q import Q


class HelpdeskBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()
        Team = get_model("HelpdeskTeam")
        cls.team = await Team.filter(name="Support").first()
        if not cls.team:
            cls.team = (await Team.create(name="Support"))[0]

    async def _user(self, name):
        User = get_model("User")
        return await User.create(name=name, email=f"{name}-{uuid.uuid4().hex[:6]}@x.com")

    async def _team(self, method, member_ids=()):
        Team = get_model("HelpdeskTeam")
        vals = {"name": f"Team-{uuid.uuid4().hex[:6]}", "assignment_method": method}
        if member_ids:
            vals["members"] = [["L", mid] for mid in member_ids]
        return (await Team.create(**vals))[0]

    async def _ticket(self, **vals):
        Ticket = get_model("HelpdeskTicket")
        vals.setdefault("name", "Test ticket")
        vals.setdefault("team", self.team)
        return (await Ticket.create(**vals))[0]

    async def _reload(self, ticket):
        Ticket = get_model("HelpdeskTicket")
        return await Ticket.filter(id=ticket.id).first()


class TestStageAndLifecycle(HelpdeskBase):
    async def test_default_stage_is_first(self):
        t = await self._ticket(name="Needs a stage")
        await t.fetch_related("stage")
        self.assertIsNotNone(t.stage)
        self.assertEqual(t.stage.name, "New")

    async def test_close_sets_closed_at(self):
        t = await self._ticket(name="To close")
        await t.action_close()
        t = await self._reload(t)
        await t.fetch_related("stage")
        self.assertTrue(t.stage.is_close)
        self.assertIsNotNone(t.closed_at)

    async def test_reopen_clears_closed_at(self):
        t = await self._ticket(name="To reopen")
        await t.action_close()
        t = await self._reload(t)
        await t.action_reopen()
        t = await self._reload(t)
        await t.fetch_related("stage")
        self.assertFalse(t.stage.is_close)
        self.assertIsNone(t.closed_at)

    async def test_merge_links_and_archives(self):
        Ticket = get_model("HelpdeskTicket")
        a = await self._ticket(name="Primary")
        b = await self._ticket(name="Duplicate")
        await a.merge_tickets([b])
        merged = await Ticket.filter(id=b.id, active=False).first()
        self.assertIsNotNone(merged)
        await merged.fetch_related("merged_into")
        self.assertEqual(merged.merged_into.id, a.id)
        self.assertFalse(merged.active)

    async def test_chatter_is_enabled(self):
        Ticket = get_model("HelpdeskTicket")
        self.assertTrue(Ticket._collaborate)
        self.assertTrue(Ticket._track)


class TestAssignment(HelpdeskBase):
    async def _assignee_id(self, ticket):
        t = await self._reload(ticket)
        await t.fetch_related("assigned_user")
        return t.assigned_user.id if t.assigned_user else None

    async def test_manual_does_not_assign(self):
        team = await self._team("Manual", [(await self._user("m1")).id])
        t = await self._ticket(name="manual", team=team)
        self.assertIsNone(await self._assignee_id(t))

    async def test_round_robin_cycles(self):
        u1 = await self._user("rr1")
        u2 = await self._user("rr2")
        ids = sorted([u1.id, u2.id])
        team = await self._team("Round-Robin", ids)
        t1 = await self._ticket(name="rr-1", team=team)
        t2 = await self._ticket(name="rr-2", team=team)
        t3 = await self._ticket(name="rr-3", team=team)
        self.assertEqual(await self._assignee_id(t1), ids[0])
        self.assertEqual(await self._assignee_id(t2), ids[1])
        self.assertEqual(await self._assignee_id(t3), ids[0])  # wrapped

    async def test_balanced_picks_least_loaded(self):
        u1 = await self._user("bal1")
        u2 = await self._user("bal2")
        team = await self._team("Balanced", [u1.id, u2.id])
        # Pre-load u1 with an explicit assignment (skips auto-assign).
        await self._ticket(name="preload", team=team, assigned_user=u1)
        t = await self._ticket(name="balanced", team=team)
        self.assertEqual(await self._assignee_id(t), u2.id)

    async def test_random_picks_a_member(self):
        u1 = await self._user("rnd1")
        u2 = await self._user("rnd2")
        team = await self._team("Random", [u1.id, u2.id])
        t = await self._ticket(name="random", team=team)
        self.assertIn(await self._assignee_id(t), {u1.id, u2.id})


class TestTeamIsolationRule(HelpdeskBase):
    async def test_team_rule_q_scopes_to_members(self):
        """Q(team__members__id__eq=uid) returns only tickets of teams the user is a
        member of — the expression the helpdesk_user_group record rule applies."""
        Ticket = get_model("HelpdeskTicket")
        agent = await self._user("agent")
        team_a = await self._team("Manual", [agent.id])
        team_b = await self._team("Manual")  # agent is NOT a member
        await self._ticket(name="in-team-a", team=team_a)
        await self._ticket(name="in-team-b", team=team_b)

        scoped = await Ticket.filter(Q(team__members__id__eq=agent.id)).all()
        names = {t.name for t in scoped}
        self.assertIn("in-team-a", names)
        self.assertNotIn("in-team-b", names)
