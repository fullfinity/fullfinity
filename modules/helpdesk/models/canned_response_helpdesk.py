# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CannedResponseHelpdesk(Model):
    """Scope canned responses by support team.

    Support is where reusable wording matters most, and where "shared with everyone" is too
    blunt: the billing queue's refund script is noise to the technical queue. A response with
    no `team` stays visible to everyone (the core behaviour); one with a team is offered only
    to that team's members."""

    __inherit__ = "CannedResponse"

    team = ManyToOne(
        "HelpdeskTeam",
        related_name="canned_responses",
        on_delete="CASCADE",
        description="Team",
        hint="Leave empty to offer this response to every team.",
    )

    async def _visibility_q(cls, user):
        """Narrow the core visibility by team membership: untargeted responses, plus those
        targeted at a team this user belongs to."""
        base = await super()._visibility_q(user)
        member_of = list(
            await get_model("FkHelpdeskTeamMember")
            .filter(user=user.id)
            .values_list("team", flat=True)
            .all()
        )
        if not member_of:
            return base & Q(team=None)
        return base & (Q(team=None) | Q(team__in=member_of))
