# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EquipmentMrp(Model):
    """Links a maintainable equipment to the manufacturing work center it belongs to,
    so shop-floor breakdowns are visible against production capacity."""

    __inherit__ = "Equipment"

    work_center = ManyToOne(
        "WorkCenter",
        related_name="equipment",
        description="Work Center",
        on_delete="SET NULL",
        hint="The manufacturing work center this equipment is part of.",
    )
