# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EventTag(Model):
    """A free-form label on an event (filterable chips in the public listing)."""

    _verbose_name = "Event Tag"
    _name_field = "name"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    color = Char(max_length=32, description="Color")

    events = ManyToMany("Event", through="EventEventTag", related_name="tags", description="Events", clone=False)


class EventEventTag(Model):
    """M2M through table for Event <-> EventTag."""

    _verbose_name = "Event Tag Link"

    event = ManyToOne("Event", related_name="event_tag_links", on_delete="CASCADE", required=True)
    tag = ManyToOne("EventTag", related_name="tag_event_links", on_delete="CASCADE", required=True)
