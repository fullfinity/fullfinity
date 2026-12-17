# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class MaintenanceStage(Model):
    """A column in the maintenance request pipeline. `is_done` marks terminal stages
    (the request is finished) — the same primitive as HelpdeskStage.is_close. A done
    stage additionally flagged `is_scrap` retires the equipment rather than returning
    it to service."""

    _verbose_name = "Maintenance Stage"
    _order_by = ["sequence ASC"]

    sequence = Integer(default=10)
    name = Char(max_length=255, index=True, required=True, description="Stage Name", translate=True)
    fold = Boolean(default=False, description="Collapsed by Default")
    is_done = Boolean(
        default=False,
        description="Closed",
        hint="Requests moved to this stage count as closed, whether repaired or scrapped.",
    )
    is_scrap = Boolean(
        default=False,
        description="Scrapped",
        hint="Used with Closed: the equipment is retired instead of returned to service.",
    )
