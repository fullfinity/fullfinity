# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CrmStage(Model):
    _verbose_name = "Stage"
    _order_by = ["sequence ASC"]

    sequence = Integer(default=10)
    name = Char(max_length=255, index=True, description="Stage Name", translate=True)
    probability = Float(default=0, description="Probability (%)")
    is_won = Boolean(default=False, description="Won", hint="Deals moved to this stage count as won.")
    is_lost = Boolean(default=False, description="Lost", hint="Deals moved to this stage count as lost.")
    fold = Boolean(default=False, description="Collapsed by Default")

    # BLANK MEANS SHARED, as on ProjectTaskStage and on `company` throughout: a stage with
    # no team is the company's standard pipeline and appears for everyone, while a stage
    # naming a team belongs to that team's board alone. Existing stages stay blank, so
    # nothing changes for an install that wants one pipeline.
    team = ManyToOne(
        "SalesTeam",
        related_name="stages",
        description="Sales Team",
        on_delete="CASCADE",
        hint="Leave empty to offer this stage to every team.",
    )

    async def resolve_for_team(cls, team_id, **flags):
        """The stage a lead of `team_id` lands in: that team's own first, else a shared
        one — never another team's. `flags` narrow it (`is_won=True`, `is_lost=True`).

        Every place that moves a lead to a stage asks here. Each used to take the first
        matching stage of ANY team, so with team pipelines a won lead could land in
        another team's Won column and vanish from its own board.
        """
        query = cls.filter(**flags).order_by("sequence ASC")
        if team_id:
            own = await query.filter(team=team_id).first()
            if own:
                return own
        return await query.filter(team=None).first()
