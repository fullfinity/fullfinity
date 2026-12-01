# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SalesTeam(Model):
    _verbose_name = "Sales Team"
    _track = True
    name = Char(max_length=255, index=True, description="Team Name", required=True, translate=True)
    members = ManyToMany(
        "User",
        related_name="in_sales_teams",
        through="FkTeamUser",
        description="Members",
        clone=False,
        filter="Q(groups__identifier='core_internal')",
    )
    team_leader = ManyToOne(
        "User",
        related_name="leader_of_teams",
        description="Team Leader",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    # Defaults to the creating company; leave empty for a team that spans all companies.
    company = ManyToOne(
        "Company",
        related_name="sales_teams",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
        hint="Leave empty for a team shared across all companies.",
    )
    email_alias = Char(
        max_length=100,
        description="Email Alias",
        hint="Email to it becomes a lead for the team. 'sales' takes sales@ any domain your mailboxes "
        "receive; write a full address (sales@acme.com) when several companies share one mailbox.",
    )
    # The EmailRoute kept in sync with email_alias (EmailRoute.sync_alias).
    email_route = ManyToOne(
        "EmailRoute",
        related_name="sales_teams",
        description="Email Route",
        on_delete="SET NULL",
    )
    # Track round-robin position for each team
    last_assigned_member_id = Integer(
        description="Last Assigned Member ID",
        hint="Used for round-robin assignment tracking",
        default=0,
    )

    # Grouped by the database, one row per team — the count a list of teams shows, and
    # the label on the button that opens the pipeline behind it.
    lead_count = Integer(aggregate=Count("leads"), store=False, description="Opportunities")

    async def action_view_pipeline(self):
        """Open this team's pipeline.

        `default_team` is what makes it the team's own board: the kanban resolves
        `group_scope: team` against it, so the lanes are this team's stages plus the
        company-wide ones rather than every stage in the install.
        """
        return await get_action(
            identifier="pipeline_action",
            global_filter=f"Q(team__id={self.id})",
            replace_filter=True,
            ctx={"default_team": self.id},
        )

    async def resolve_default(cls, user=None):
        """The team a lead falls to when nothing more specific applies.

        The user's own team → the team shipped in `data/` → any team at all. Never
        raises: an unteamed lead is perfectly valid, so a install with no teams gets
        None back rather than an error.
        """
        if user:
            await user.fetch_related("in_sales_teams")
            if user.in_sales_teams:
                return user.in_sales_teams[0]
        seeded = await cls.filter(identifier="crm_sales_team_default").first()
        if seeded:
            return seeded
        return await cls.filter().order_by("id ASC").first()

    async def get_next_member_round_robin(self):
        """
        Get the next team member using round-robin assignment.
        Returns the User to assign, or None if team has no members.
        """
        await self.fetch_related("members")
        if not self.members:
            return None

        # Sort members by ID for consistent ordering
        member_list = sorted(self.members, key=lambda m: m.id)
        if not member_list:
            return None

        # Find next member after last assigned
        last_id = self.last_assigned_member_id
        next_member = None

        # Find the first member with ID greater than last assigned
        for member in member_list:
            if member.id > last_id:
                next_member = member
                break

        # If no member found (wrapped around), start from beginning
        if not next_member:
            next_member = member_list[0]

        # Update last assigned
        self.last_assigned_member_id = next_member.id
        await self.save()

        return next_member

    async def create(cls, records):
        result = await super().create(records)
        for owner in result:
            if owner.email_alias:
                await owner._sync_sales_team_alias()
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "email_alias" in vals:
            for owner in records:
                await owner._sync_sales_team_alias()
        return result

    async def _sync_sales_team_alias(self):
        """Mail to the alias creates a lead for this team (EmailRoute.sync_alias)."""
        await get_model("EmailRoute").sync_alias(self, "CrmLead", {"team": self.id})


class FkTeamUser(Model):
    user = ManyToOne("User", related_name="user_teams", on_delete="CASCADE")
    sales_team = ManyToOne("SalesTeam", related_name="team_users", on_delete="CASCADE")
