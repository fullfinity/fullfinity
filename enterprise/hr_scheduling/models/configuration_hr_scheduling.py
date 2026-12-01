# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConfigurationScheduling(Model):
    """Scheduling settings, added to the base Configuration and surfaced on the Scheduling
    Setup tab. Company-scoped so each company runs its own roster policy."""

    __inherit__ = "Configuration"

    scheduling_open_shifts = Boolean(
        default=True,
        description="Allow Open Shifts",
        company_scoped=True,
        groups=["scheduling_manager_group"],
        hint="Let a shift be created with no assignee yet (it waits in the board's "
        "Open Shifts row). Turn off to require every shift to name an employee.",
    )
    scheduling_bidding = Boolean(
        default=True,
        description="Shift Bidding",
        company_scoped=True,
        groups=["scheduling_manager_group"],
        hint="Let employees bid on published open shifts; the planner accepts one bid "
        "to fill the shift. Turn off to assign every open shift directly.",
    )
    scheduling_swaps = Boolean(
        default=True,
        description="Shift Swaps",
        company_scoped=True,
        groups=["scheduling_manager_group"],
        hint="Let an employee offer one of their published shifts for a colleague to "
        "take over; the planner approves the hand-off. Turn off to lock the roster.",
    )
    scheduling_notify_on_publish = Boolean(
        default=True,
        description="Notify on Publish",
        company_scoped=True,
        groups=["scheduling_manager_group"],
        hint="When the week is published, send each scheduled employee an in-app "
        "notification summarising their shifts.",
    )
    scheduling_recurrence_weeks = Integer(
        default=8,
        description="Repeat Horizon (weeks)",
        company_scoped=True,
        groups=["scheduling_manager_group"],
        hint="How many weeks ahead 'Repeat weekly' clones a shift (each copy is a Draft "
        "the planner can adjust or publish).",
    )
