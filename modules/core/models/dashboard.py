# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class DashboardPreference(Model):
    _verbose_name = "Dashboard Preference"
    _order_by = ["sequence ASC", "id ASC"]
    """Stores user-specific personal dashboard layout and widget configurations."""

    user = ManyToOne(
        "User",
        related_name="dashboard_preferences",
        default=lambda self: get_current_user(self),
        on_delete="CASCADE",
        required=True,
        description="User",
    )
    dashboard_id = Char(
        max_length=100,
        required=True,
        index=True,
        description="Dashboard Identifier",
    )
    name = Char(
        max_length=255,
        required=True,
        default="My Dashboard",
        description="Dashboard Name",
    )
    sequence = Integer(
        default=10,
        description="Display order",
    )
    layout = JSON(
        default=[],
        description="Widget layout positions",
    )
    widgets = JSON(
        default=[],
        description="Widget configurations",
    )
