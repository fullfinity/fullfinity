# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EventRoom(Model):
    """A place an agenda track happens — a physical room or a virtual stage."""

    _verbose_name = "Room"
    _name_field = "name"
    _order_by = ["sequence ASC", "id ASC"]

    event = ManyToOne("Event", related_name="rooms", on_delete="CASCADE", required=True, description="Event")
    name = Char(max_length=255, required=True, description="Name")
    capacity = Integer(default=0, description="Capacity")
    location = Char(max_length=255, description="Location", hint="Floor / building, for on-site rooms.")
    is_virtual = Boolean(default=False, description="Virtual")
    virtual_url = Char(url=True, max_length=1024, description="Virtual URL")
    sequence = Integer(default=10, description="Sequence")

    tracks = OneToMany(related_model="EventTrack", related_name="room", description="Tracks")
