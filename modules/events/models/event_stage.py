# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EventStage(Model):
    """A column on the agenda-planning kanban (e.g. "Proposal", "Confirmed").

    A global reference (not per-event), seeded from ``data/data.yaml`` so the
    board has sensible columns on first run. Tracks are dragged between stages.
    """

    _verbose_name = "Track Stage"
    _name_field = "name"
    _order_by = ["sequence ASC", "id ASC"]

    name = Char(max_length=255, required=True, description="Name", translate=True)
    sequence = Integer(default=10, description="Sequence")
    is_default = Boolean(default=False, description="Default", hint="New tracks land in this stage.")
    fold = Boolean(default=False, description="Collapsed by Default", hint="Collapse this column on the board by default.")

    tracks = OneToMany(related_model="EventTrack", related_name="stage", description="Tracks")
