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
    fold = Boolean(default=False, description="Folded by default in Kanban")
    is_done = Boolean(
        default=False,
        description="Closing Stage",
        hint="Requests in this stage are considered completed (repaired or scrapped).",
    )
    is_scrap = Boolean(
        default=False,
        description="Scrap Stage",
        hint="A closing stage that marks the equipment as scrapped instead of returning it to service.",
    )
