import random

from fullfinity.engine.base import *


class HelpdeskTeam(Model):
    """A support queue. Owns its members and an assignment policy; new tickets are
    routed to a member per `assignment_method` (the SalesTeam round-robin pattern,
    generalised to balanced/random/manual)."""

    _verbose_name = "Helpdesk Team"
    _track = True

    name = Char(max_length=255, index=True, required=True, description="Team Name")
    members = ManyToMany(
        "User",
        related_name="in_helpdesk_teams",
        through="FkHelpdeskTeamMember",
        description="Members",
    )
    team_leader = ManyToOne(
        "User",
        related_name="leader_of_helpdesk_teams",
        description="Team Leader",
        on_delete="SET NULL",
    )
    assignment_method = Selection(
        choices=["Manual", "Round-Robin", "Balanced", "Random"],
        default="Manual",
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
    )

    email_alias = Char(
        max_length=100,
        description="Email Alias",
        hint="Local-part of the support address (e.g. 'support' for support@yourdomain). "
        "Inbound email to it creates tickets on this team.",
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
        """Keep an EmailRoute in lock-step with `email_alias`: inbound mail to the
        alias creates a HelpdeskTicket on this team. Clearing the alias deactivates
        the route."""
        EmailRoute = get_model("EmailRoute")
        await self.fetch_related("email_route")
        alias = (self.email_alias or "").strip().lower()

        if not alias:
            if self.email_route:
                await self.email_route.update(active=False)
            return

        defaults = {"team": self.id, "channel": "Email"}
        if self.email_route:
            await self.email_route.update(
                address=alias, active=True, defaults=defaults, company=self.company_id
            )
        else:
            route = (
                await EmailRoute.create(
                    address=alias,
                    target_model="HelpdeskTicket",
                    target_name_field="name",
                    defaults=defaults,
                    company=self.company_id,
                    active=True,
                )
            )[0]
            await self.update(email_route=route)

    @Model.calculate()
    async def compute_open_ticket_count(self):
        for record in self:
            if not record.id:
                record.open_ticket_count = 0
                continue
            Ticket = get_model("HelpdeskTicket")
            record.open_ticket_count = await Ticket.filter(
                team=record, stage__is_close__eq=False
            ).count()

    async def next_assignee(self):
        """Pick the next assignee for a new ticket per `assignment_method`.

        Returns a User, or None for Manual / a team with no members.
        """
        method = self.assignment_method or "Manual"
        if method == "Manual":
            return None

        await self.fetch_related("members")
        members = sorted(self.members or [], key=lambda m: m.id)
        if not members:
            return None

        if method == "Round-Robin":
            last_id = self.last_assigned_member_id or 0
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
