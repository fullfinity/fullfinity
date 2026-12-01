# SPDX-License-Identifier: Apache-2.0
import random

from fullfinity.engine.base import *


class MaintenanceTeam(Model):
    """A maintenance crew. Owns its technicians and an assignment policy; new
    requests are routed to a member per `assignment_method` (the same
    balanced/round-robin/random pattern the support teams use)."""

    _verbose_name = "Maintenance Team"
    _track = True

    name = Char(max_length=255, index=True, required=True, description="Team Name", translate=True)
    members = ManyToMany(
        "User",
        related_name="in_maintenance_teams",
        through="FkMaintenanceTeamMember",
        description="Technicians",
        filter="Q(groups__identifier='core_internal')",
    )
    team_leader = ManyToOne(
        "User",
        related_name="leader_of_maintenance_teams",
        description="Team Leader",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    assignment_method = Selection(
        choices=["Manual", "Round-Robin", "Balanced", "Random"],
        default="Manual",
        max_length=20,
        description="Assignment Method",
        hint="How a new request is assigned to a technician.",
    )
    last_assigned_member_id = Integer(
        default=0,
        description="Last Assigned Member ID",
        hint="Round-robin cursor.",
    )
    company = ManyToOne(
        "Company",
        related_name="maintenance_teams",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )
    open_request_count = Integer(
        default=0,
        description="Open Requests",
        calculate="compute_open_request_count",
        store=False,
    )

    @Model.calculate()
    async def compute_open_request_count(self):
        """Open requests per team — ONE grouped query for the whole page.

        Not an `aggregate=Count(...)`: "open" is the STAGE's `is_done`, and an aggregate's
        filter may only test the counted row's own columns.
        """
        records = [record for record in self]
        for record in records:
            record.open_request_count = 0
        ids = [record.id for record in records if record.id]
        if not ids:
            return

        rows = (
            await get_model("MaintenanceRequest")
            .filter(Q(team__in=ids), stage__is_done__eq=False)
            .order_by()
            .annotate(open_count=Count())
            .group_by("team__id")
            .all()
        )
        by_parent = {row["team__id"]: row.get("open_count") or 0 for row in rows}
        for record in records:
            record.open_request_count = by_parent.get(record.id, 0)

    async def next_assignee(self):
        """Pick the next technician for a new request per `assignment_method`.
        Returns a User, or None for Manual / a team with no members."""
        method = self.assignment_method or "Manual"
        if method == "Manual":
            return None

        await self.fetch_related("members")
        members = sorted(self.members or [], key=lambda m: m.id)
        if not members:
            return None

        if method == "Round-Robin":
            last_id = self.last_assigned_member_id
            nxt = next((m for m in members if m.id > last_id), members[0])
            await self.update(last_assigned_member_id=nxt.id)
            return nxt

        if method == "Random":
            return random.choice(members)

        if method == "Balanced":
            Request = get_model("MaintenanceRequest")
            best, best_count = None, None
            for m in members:
                count = await Request.filter(
                    technician=m, team=self, stage__is_done__eq=False
                ).count()
                if best_count is None or count < best_count:
                    best, best_count = m, count
            return best

        return None


class FkMaintenanceTeamMember(Model):
    user = ManyToOne("User", related_name="user_maintenance_teams", on_delete="CASCADE")
    team = ManyToOne("MaintenanceTeam", related_name="team_members", on_delete="CASCADE")
