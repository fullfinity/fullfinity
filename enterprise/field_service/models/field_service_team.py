# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class FieldServiceTeam(Model):
    """A crew of field technicians with a dispatcher. Jobs are assigned to a team and
    then to an individual technician within it."""

    _verbose_name = "Field Service Team"

    name = Char(max_length=100, required=True, description="Name", translate=True)
    dispatcher = ManyToOne(
        "User",
        related_name="field_service_teams_dispatched",
        description="Dispatcher",
        on_delete="SET NULL",
        hint="Coordinates this team's schedule and watches the dispatch map.",
        filter="Q(groups__identifier='core_internal')",
    )
    members = ManyToMany(
        "User",
        through="FkFieldServiceTeamMember",
        related_name="field_service_teams",
        description="Technicians",
        filter="Q(groups__identifier='core_internal')",
    )
    color = Char(max_length=7, description="Color", hint="A swatch from the tag palette.")
    active = Boolean(default=True, description="Active")
    company = ManyToOne(
        "Company",
        related_name="field_service_teams",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
        required=True,
    )


class FkFieldServiceTeamMember(Model):
    """Junction: a team's technician members."""

    _verbose_name = "Field Service Team Member"

    team = ManyToOne(
        "FieldServiceTeam",
        related_name="member_links",
        required=True,
        on_delete="CASCADE",
    )
    user = ManyToOne(
        "User",
        related_name="field_service_team_member_links",
        required=True,
        on_delete="CASCADE",
    )
