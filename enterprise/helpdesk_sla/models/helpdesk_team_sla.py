# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The team's business-hours calendar — SLA-only, so it lives in the SLA add-on, not base
helpdesk. (`sla_policies` is the back-ref from `HelpdeskSLA.team`, so it appears on the team
automatically when this module is installed; no need to declare it here.)"""

from fullfinity.engine.base import *


class HelpdeskTeamSla(Model):
    __inherit__ = "HelpdeskTeam"

    work_schedule = ManyToOne(
        "WorkSchedule",
        related_name="helpdesk_teams",
        description="Business Hours",
        on_delete="SET NULL",
        hint="The team's working calendar — SLA deadlines are counted against it. Empty means 24/7.",
    )
