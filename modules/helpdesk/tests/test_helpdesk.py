# SPDX-License-Identifier: Apache-2.0
"""
Helpdesk Phase 1 — backend core tests.

Covers: default-stage on create, the four assignment methods, close/reopen
stamping closed_at, merge, collaboration opt-in, and the team-isolation record-rule
Q-expression (enforcement itself runs in the request path; here we validate the
expression scopes correctly, as in hr_timeoff's TestRecordRuleScoping).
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
            vals["members"] = [["link", mid] for mid in member_ids]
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

    async def test_collaboration_is_enabled(self):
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


class TestAssignmentResolves(HelpdeskBase):
    """A queue that assigns nobody notifies nobody.

    Followers come from `assigned_user`, so an unowned ticket reaches no inbox, raises no
    badge and sends no toast — it is worked only by whoever thinks to look at the board. That
    is the state a fresh install used to start in, and it is why a live chat could be answered
    by silence while the widget promised a reply in a few minutes.
    """

    async def test_a_new_team_assigns_by_default(self):
        # Not Manual: nothing has to be configured for a new queue to route its work.
        Team = get_model("HelpdeskTeam")
        team = (await Team.create(name=f"Fresh-{uuid.uuid4().hex[:6]}"))[0]
        self.assertEqual(team.assignment_method, "Balanced")

    async def test_the_shipped_team_assigns_by_default(self):
        # The team every install starts with, seeded in data/.
        team = await get_model("HelpdeskTeam").filter(identifier="helpdesk_team_support").first()
        if not team:
            self.skipTest("the shipped Support team is not seeded in this database")
        self.assertNotEqual(
            team.assignment_method, "Manual",
            "the out-of-the-box team leaves every ticket unowned",
        )

    async def test_a_team_with_no_members_falls_back_to_its_leader(self):
        # A queue someone is still building. The leader owns it by definition, so they are a
        # better answer than nobody.
        leader = (await self._user("lead1"))[0]
        Team = get_model("HelpdeskTeam")
        team = (await Team.create(
            name=f"Leaderled-{uuid.uuid4().hex[:6]}",
            assignment_method="Balanced",
            team_leader=leader,
        ))[0]

        ticket = await self._ticket(name="no members", team=team)
        t = await self._reload(ticket)
        await t.fetch_related("assigned_user")
        self.assertIsNotNone(t.assigned_user, "a memberless team assigned the ticket to nobody")
        self.assertEqual(t.assigned_user.id, leader.id)

    async def test_members_still_win_over_the_leader(self):
        # The fallback is a fallback — a team with agents rotates among the agents.
        leader = (await self._user("lead2"))[0]
        member = (await self._user("mem2"))[0]
        Team = get_model("HelpdeskTeam")
        team = (await Team.create(
            name=f"Both-{uuid.uuid4().hex[:6]}",
            assignment_method="Balanced",
            team_leader=leader,
            members=[["link", [member.id]]],
        ))[0]

        ticket = await self._ticket(name="has members", team=team)
        t = await self._reload(ticket)
        await t.fetch_related("assigned_user")
        self.assertEqual(t.assigned_user.id, member.id)

    async def test_manual_still_means_manual(self):
        # Manual is a deliberate choice for a queue a human triages; the fallback must not
        # quietly overrule it.
        leader = (await self._user("lead3"))[0]
        Team = get_model("HelpdeskTeam")
        team = (await Team.create(
            name=f"Manual-{uuid.uuid4().hex[:6]}",
            assignment_method="Manual",
            team_leader=leader,
        ))[0]

        ticket = await self._ticket(name="manual queue", team=team, channel="Email")
        t = await self._reload(ticket)
        await t.fetch_related("assigned_user")
        self.assertIsNone(t.assigned_user)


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


class TestAutoFollow(HelpdeskBase):
    """`_follow_fields = ["assigned_user"]` on HelpdeskTicket: the assignee's contact
    is auto-subscribed as a Follower on create and on every reassignment — idempotent
    and additive (a hand-off keeps the prior follower)."""

    async def _follower_contact_ids(self, ticket):
        Ticket = get_model("HelpdeskTicket")
        reloaded = await Ticket.filter(id=ticket.id).prefetch_related("followers").first()
        return {c.id for c in (reloaded.followers or [])}

    async def test_followers_relation_is_navigable(self):
        """The injected `followers` M2M(Contact) is a real relation: addable via [["link"]],
        prefetchable, and traversable in Q — including the follower→user hop that a
        record rule (Q(followers__user__id=uid)) relies on."""
        Ticket = get_model("HelpdeskTicket")
        u = await self._user("nav")
        await u.fetch_related("contact")
        cid = u.contact.id
        t = await self._ticket(name="navigable")
        await t.update(followers=[["link", cid]])
        # navigable + prefetchable
        reloaded = await Ticket.filter(id=t.id).prefetch_related("followers").first()
        self.assertIn(cid, {c.id for c in (reloaded.followers or [])})
        # Q traversal: by follower contact, and by follower→user (the record-rule path)
        by_contact = await Ticket.filter(Q(followers__id__eq=cid)).all()
        self.assertIn(t.id, {x.id for x in by_contact})
        by_user = await Ticket.filter(Q(followers__user__id__eq=u.id)).all()
        self.assertIn(t.id, {x.id for x in by_user})

    async def test_assignee_followed_on_create(self):
        u = await self._user("af-create")
        await u.fetch_related("contact")
        t = await self._ticket(name="followed", team=self.team, assigned_user=u)
        self.assertIn(u.contact.id, await self._follower_contact_ids(t))

    async def test_no_follower_when_unassigned(self):
        # Support team has no members, so _auto_assign leaves it unassigned → no follower.
        t = await self._ticket(name="orphan", team=self.team)
        self.assertEqual(await self._follower_contact_ids(t), set())

    async def test_reassignment_is_additive(self):
        u1 = await self._user("af-old")
        u2 = await self._user("af-new")
        await u1.fetch_related("contact")
        await u2.fetch_related("contact")
        t = await self._ticket(name="handoff", team=self.team, assigned_user=u1)
        await t.update(assigned_user=u2)
        followers = await self._follower_contact_ids(t)
        # New assignee added; previous one retained (never auto-unfollowed).
        self.assertIn(u2.contact.id, followers)
        self.assertIn(u1.contact.id, followers)

    async def test_idempotent_no_duplicate_rows(self):
        u = await self._user("af-idem")
        await u.fetch_related("contact")
        t = await self._ticket(name="idem", team=self.team, assigned_user=u)
        # Re-write the same assignee — must not add a second follower row.
        await t.update(assigned_user=u)
        followers = [c for c in await self._follower_contact_ids(t) if c == u.contact.id]
        self.assertEqual(len(followers), 1)


class TestCreatedClosed(HelpdeskBase):
    """A ticket raised straight into a closing stage is closed from the moment it exists.
    It used to get no `closed_at` (only `update()` stamped one), so it never counted as
    solved on the Overview and the reopen window had nothing to measure from."""

    async def test_created_in_closing_stage_is_stamped(self):
        solved = await get_model("HelpdeskStage").filter(is_close=True).order_by("sequence ASC").first()
        t = await self._ticket(name="Answered on the phone", stage=solved)
        t = await self._reload(t)
        self.assertIsNotNone(t.closed_at)

    async def test_created_open_is_not_stamped(self):
        t = await self._ticket(name="Still open")
        t = await self._reload(t)
        self.assertIsNone(t.closed_at)

    async def test_default_stage_is_a_record(self):
        # The new-ticket form hydrates this default; a bare id arrives as a nameless stub.
        ticket = await self._ticket(name="Default stage")
        stage = await ticket._default_stage()
        self.assertEqual(stage.name, "New")


class TestAgentReply(HelpdeskBase):
    """A public message on a ticket from STAFF is an agent's answer: they follow the ticket
    and claim it when nobody owns it. Anyone else's message is not — a portal login is a
    User too, and the customer's colleague replying through the portal used to be handed
    the ticket as its assignee."""

    async def _post(self, ticket, author_contact, message_type="Message"):
        return await get_model("Message").create(
            content="Reply", name="Re", author=author_contact,
            message_type=message_type, model="HelpdeskTicket", document=ticket.id,
        )

    async def test_staff_reply_claims_unowned_ticket(self):
        agent = await self._user("agent-reply")
        await agent.fetch_related("contact")
        t = await self._ticket(name="Unowned")
        await self._post(t, agent.contact)
        t = await self._reload(t)
        self.assertEqual(t.assigned_user_id, agent.id)

    async def test_portal_reply_does_not_claim(self):
        Group = get_model("Group")
        customer = (await get_model("Contact").create(name=f"Cust {uuid.uuid4().hex[:6]}"))[0]
        colleague = (await get_model("Contact").create(name=f"Colleague {uuid.uuid4().hex[:6]}"))[0]
        user = await self._user("portal-colleague")
        portal_group = await Group.filter(identifier__eq="core_portal").first()
        await user.update(groups=[["set", [portal_group.id]]], contact=colleague)
        t = await self._ticket(name="Customer side", contact=customer)
        await self._post(t, colleague)
        t = await self._reload(t)
        self.assertIsNone(t.assigned_user_id)

    async def test_internal_note_does_not_claim(self):
        agent = await self._user("agent-note")
        await agent.fetch_related("contact")
        t = await self._ticket(name="Noted")
        await self._post(t, agent.contact, message_type="Note")
        t = await self._reload(t)
        self.assertIsNone(t.assigned_user_id)


class TestEmailedReplyReopens(HelpdeskBase):
    """A customer answering a closed ticket's email reopens it, as a portal reply does.

    The reply was threaded onto the ticket with no author, so nothing could tell it was the
    customer's: replying by email never reopened anything.
    """

    async def test_threaded_email_reply_from_the_customer_reopens(self):
        from email.message import EmailMessage

        address = f"customer-{uuid.uuid4().hex[:6]}@example.com"
        customer = (await get_model("Contact").create(name="Emailing Customer", email=address))[0]
        ticket = await self._ticket(name="Printer offline", contact=customer.id)
        await ticket.action_close()

        tracking = f"{uuid.uuid4().hex}@fullfinity"
        await get_model("Message").create(
            content="Your ticket is solved.", name="Re: Printer offline", message_type="Message",
            model="HelpdeskTicket", document=ticket.id, tracking_identifier=tracking,
        )
        reply = EmailMessage()
        reply["From"] = f"Emailing Customer <{address}>"
        reply["To"] = "support@example.com"
        reply["Subject"] = "Re: Printer offline"
        reply["Message-ID"] = f"<{uuid.uuid4().hex}@mail.example.com>"
        reply["In-Reply-To"] = f"<{tracking}>"
        reply.set_content("It's offline again.")

        server = await get_model("IncomingMailServer").new({"name": "Inbox", "server": "imap.example.com"})
        self.assertTrue(await server._process_inbound_email(reply))

        message = await get_model("Message").filter(
            model="HelpdeskTicket", document=ticket.id, author=customer.id).first()
        self.assertIsNotNone(message, "the emailed reply is authored by the customer's contact")
        ticket = await self._reload(ticket)
        await ticket.fetch_related("stage")
        self.assertFalse(ticket.stage.is_close, "the customer's emailed reply reopened the ticket")
