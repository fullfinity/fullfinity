# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationProjects(Model):
    """Projects configuration — feature toggles for optional project features."""

    __inherit__ = "Configuration"

    projects_use_subtasks = Boolean(
        default=False,
        description="Sub-tasks",
        hint="Allow breaking a task into sub-tasks (parent/child).",
        groups=["projects_manager_group"],
    )
    projects_use_milestones = Boolean(
        default=False,
        description="Milestones",
        hint="Group tasks under project milestones with target dates.",
        groups=["projects_manager_group"],
    )
