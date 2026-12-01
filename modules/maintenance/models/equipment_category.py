# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EquipmentCategory(Model):
    """A grouping of equipment (Machines, Vehicles, IT, HVAC, ...). A model — not a
    Selection — so installs add their own categories without a code change."""

    _verbose_name = "Equipment Category"
    _order_by = ["sequence ASC", "name ASC"]

    sequence = Integer(default=10)
    name = Char(max_length=255, index=True, required=True, description="Category", translate=True)
    note = Text(description="Description")
