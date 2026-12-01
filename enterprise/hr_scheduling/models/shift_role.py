# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ShiftRole(Model):
    """A staffing role on the scheduling board — e.g. Cashier, Barista, Nurse, Picker.

    Shifts are opened and filled against a role, so an **open shift** reads as "we
    need a Cashier, 9–5" independent of who ends up covering it. This is the shift-
    world notion of a role (a slot to staff), deliberately kept separate from the
    formal HR ``JobPosition`` on the employee record. Configured from the Scheduling
    Setup tab, never its own top-level menu.
    """

    _verbose_name = "Shift Role"
    _name_field = "name"
    _order_by = ["name ASC"]

    name = Char(max_length=128, required=True, index=True, description="Role")
    color = Char(
        max_length=16,
        default="#4C6EF5",
        description="Color",
        hint="Bar color for shifts of this role on the scheduling board (hex, e.g. #4C6EF5).",
    )
    active = Boolean(default=True, description="Active")
    company = ManyToOne(
        "Company",
        related_name="shift_roles",
        on_delete="CASCADE",
        description="Company",
        default=lambda self: get_user_company(self),
    )
