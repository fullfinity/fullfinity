# SPDX-License-Identifier: Apache-2.0
import random

from fullfinity.engine.base import *


class HelpdeskTeam(Model):
    """A support queue. Owns its members and an assignment policy; new tickets are
    routed to a member per `assignment_method` (the SalesTeam round-robin pattern,
    generalised to balanced/random/manual)."""

    _verbose_name = "Helpdesk Team"
    _track = True

    name = Char(max_length=255, index=True, required=True, description="Team Name", translate=True)
    members = ManyToMany(
        "User",
        related_name="in_helpdesk_teams",
        through="FkHelpdeskTeamMember",
        description="Members",
        filter="Q(groups__identifier='core_internal')",
    )
    team_leader = ManyToOne(
        "User",
        related_name="leader_of_helpdesk_teams",
        description="Team Leader",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    assignment_method = Selection(
        choices=["Manual", "Round-Robin", "Balanced", "Random"],
        # Balanced, not Manual. Manual means every ticket lands unowned, and since followers
        # come from `assigned_user`, an unowned ticket notifies nobody at all — the queue is
        # only worked by whoever thinks to look at it. Balanced needs no cursor, no ordering
        # decision and no configuration to be right on day one: it hands the next ticket to
        # whoever currently has the fewest open. Manual stays available for a queue a human
        # triages on purpose.
        default="Balanced",
        max_length=20,
        description="Assignment Method",
        hint="How a new ticket is assigned to a member.",
    )
    last_assigned_member_id = Integer(
        default=0,
        description="Last Assigned Member ID",
        hint="Round-robin cursor.",
    )
    company = ManyToOne(
        "Company",
        related_name="helpdesk_teams",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )

    email_alias = Char(
        max_length=100,
        description="Email Alias",
        hint="Email to it creates tickets on this team. 'support' takes support@ any domain your "
        "mailboxes receive; write a full address (support@acme.com) when several companies share "
        "one mailbox.",
    )
    # The EmailRoute kept in sync with email_alias (internal link).
    email_route = ManyToOne(
        "EmailRoute",
        related_name="helpdesk_teams",
        description="Email Route",
        on_delete="SET NULL",
    )
    open_ticket_count = Integer(
        default=0,
        description="Open Tickets",
        calculate="compute_open_ticket_count",
        store=False,
    )

    async def resolve_default(cls, contact=None):
        """The team a ticket lands on when the person raising it didn't pick one.

        Every door into the helpdesk that isn't an agent picking a queue — the portal's
        "New Ticket" page, and inbound mail with no alias of its own — has to answer "which
        queue?" without asking the customer, who has no idea what our queues are called. One
        resolution, so no two doors can route the same customer differently.

        The configured Default Team is an OVERRIDE, not a required input: a fresh install
        has nobody in Settings yet, so a blank one resolves rather than raising. Order:
        configured team -> the contact's own company's first team -> the first team there
        is. The module ships a "Support" team in `data/` (loaded on every install, demo or
        not), so the last step lands on a real install and the callers' "support isn't set
        up" branch is a guard against someone deleting every team, not a first-run state.

        `helpdesk_default_team` is deliberately NOT company_scoped — it is read on a public
        route with no logged-in user, hence no env.company_id — so the contact's company is
        what narrows the fallback instead.
        """
        # get_config, not get_param: for a ManyToOne it returns the id already coerced to
        # an int (and None for anything unusable), so the one place that parsing belongs is
        # the framework's, not here.
        Configuration = get_model("Configuration")
        team_id = await Configuration.get_config("helpdesk_default_team")
        if team_id:
            team = await cls.filter(id=team_id).first()
            if team:
                return team

        # A customer belonging to one company must not be routed into another's queue.
        # A company-less contact (or no contact at all) simply takes the first team.
        company_id = contact.company_id if contact else None
        if company_id:
            team = await cls.filter(company=company_id).order_by("id ASC").first()
            if team:
                return team

        return await cls.filter().order_by("id ASC").first()

    async def create(cls, records):
        result = await super().create(records)
        for team in result:
            await team._sync_email_route()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "email_alias" in vals:
            for team in records:
                await team._sync_email_route()
        return result

    async def _sync_email_route(self):
        """Keep an EmailRoute in lock-step with `email_alias`: inbound mail to the alias creates
        a HelpdeskTicket on this team (see EmailRoute.sync_alias)."""
        await get_model("EmailRoute").sync_alias(
            self, "HelpdeskTicket", {"team": self.id, "channel": "Email"})

    @Model.calculate()
    async def compute_open_ticket_count(self):
        """Open tickets per team — ONE grouped query for the whole page.

        Not an `aggregate=Count(...)`: "open" is the STAGE's `is_close`, and an aggregate's
        filter may only test the counted row's own columns.
        """
        records = [record for record in self]
        for record in records:
            record.open_ticket_count = 0
        ids = [record.id for record in records if record.id]
        if not ids:
            return

        rows = (
            await get_model("HelpdeskTicket")
            .filter(Q(team__in=ids), stage__is_close__eq=False)
            .order_by()
            .annotate(open_count=Count())
            .group_by("team__id")
            .all()
        )
        by_team = {row["team__id"]: row.get("open_count") or 0 for row in rows}
        for record in records:
            record.open_ticket_count = by_team.get(record.id, 0)

    async def next_assignee(self, method=None, require_online=False):
        """Pick the next assignee for a new ticket per `assignment_method`.

        Returns a User, or None for Manual / a team with no members. `method` overrides the team's
        configured policy for one call — used for live chat, where Manual isn't a viable answer
        (see HelpdeskTicket._auto_assign).

        `require_online` restricts the rotation to agents currently connected. It exists for live
        chat: routing a waiting visitor to someone who logged off yesterday is the failure the
        rotation is supposed to prevent. If nobody is online we fall back to the full membership
        rather than returning None — an owned-but-idle ticket is still reachable by email, whereas
        an unowned one notifies nobody at all.
        """
        method = method or self.assignment_method or "Manual"
        if method == "Manual":
            return None

        await self.fetch_related("members", "team_leader")
        members = sorted(self.members or [], key=lambda m: m.id)
        if not members:
            # No agents on the queue yet — a fresh install, or a team someone is still
            # building. The leader owns the queue by definition, so they are the honest
            # answer; returning None instead leaves the ticket unowned, and an unowned
            # ticket notifies NOBODY (followers come from `assigned_user`). That is how a
            # live chat can be answered by silence while the widget promises a reply.
            return self.team_leader or None

        if require_online:
            from fullfinity.engine.websocket import is_online

            db_name = env_ctx.get().db_name
            available = [m for m in members if await is_online(m.id, db_name)]
            if available:
                members = available

        if method == "Round-Robin":
            last_id = self.last_assigned_member_id
            nxt = next((m for m in members if m.id > last_id), members[0])
            await self.update(last_assigned_member_id=nxt.id)
            return nxt

        if method == "Random":
            return random.choice(members)

        if method == "Balanced":
            Ticket = get_model("HelpdeskTicket")
            best, best_count = None, None
            for m in members:
                count = await Ticket.filter(
                    assigned_user=m, team=self, stage__is_close__eq=False
                ).count()
                if best_count is None or count < best_count:
                    best, best_count = m, count
            return best

        return None


class FkHelpdeskTeamMember(Model):
    user = ManyToOne("User", related_name="user_helpdesk_teams", on_delete="CASCADE")
    team = ManyToOne("HelpdeskTeam", related_name="team_members", on_delete="CASCADE")
