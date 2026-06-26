from fullfinity.engine.base import *


class SalesTeam(Model):
    _verbose_name = "Sales Team"
    _track = True
    name = Char(max_length=255, index=True, description="Team Name", required=True)
    members = ManyToMany("User", related_name="in_sales_teams", through="FkTeamUser", description="Members")
    team_leader = ManyToOne("User", related_name="leader_of_teams", description="Team Leader", on_delete="SET NULL")
    # Track round-robin position for each team
    last_assigned_member_id = Integer(
        description="Last Assigned Member ID",
        hint="Used for round-robin assignment tracking",
        default=0,
    )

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
        last_id = self.last_assigned_member_id or 0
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


class FkTeamUser(Model):
    user = ManyToOne("User", related_name="user_teams", on_delete="CASCADE")
    sales_team = ManyToOne("SalesTeam", related_name="team_users", on_delete="CASCADE")
