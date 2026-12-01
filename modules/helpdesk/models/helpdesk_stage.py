# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class HelpdeskStage(Model):
    """A column in the ticket pipeline. `is_close` marks terminal (resolved/closed)
    stages — the same primitive as CrmStage.is_won / ProjectTaskStage.is_done."""

    _verbose_name = "Helpdesk Stage"
    _order_by = ["sequence ASC"]

    sequence = Integer(default=10)
    name = Char(max_length=255, index=True, required=True, description="Stage Name", translate=True)
    fold = Boolean(default=False, description="Folded by default in Kanban")
    is_close = Boolean(
        default=False,
        description="Closing Stage",
        hint="Tickets in this stage are considered resolved/closed.",
    )
