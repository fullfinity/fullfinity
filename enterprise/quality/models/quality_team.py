# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class QualityTeam(Model):
    _verbose_name = "Quality Team"
    _name_field = "name"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Team Name", translate=True)
    responsible = ManyToOne(
        "User",
        related_name="quality_teams",
        description="Responsible",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    active = Boolean(default=True, description="Active")

    async def resolve_default(cls):
        """The team a new control point or alert lands on: the one shipped in ``data/``,
        else whichever team exists. Returns None rather than raising — leaving a record
        unassigned is legitimate, and a DB whose seed team was archived or renamed must
        still be able to create control points."""
        team = await cls.filter(identifier="quality_team_default", active=True).first()
        if not team:
            team = await cls.filter(active=True).order_by("id ASC").first()
        return team.id if team else None
