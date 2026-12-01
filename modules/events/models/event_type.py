# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from fullfinity.modules.core.timezones import TIMEZONE_CHOICES

from .event import EVENT_MODES


class EventType(Model):
    """A reusable template of event defaults (e.g. "Webinar", "Conference").

    Selecting a type on a new event copies its defaults (mode, timezone, seating,
    auto-confirm, whether it has an agenda) so recurring event shapes are one click, not
    re-entry.
    """

    _verbose_name = "Event Type"
    _name_field = "name"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    default_mode = Selection(choices=EVENT_MODES, default="On-site", description="Default Mode")
    default_timezone = Selection(choices=TIMEZONE_CHOICES, description="Default Timezone")
    seats_limited = Boolean(default=False, description="Limit Seats")
    default_seats_max = Integer(default=0, description="Default Seats")
    auto_confirm = Boolean(default=True, description="Auto-confirm Registrations")
    has_agenda = Boolean(
        default=True, description="Has Agenda",
        hint="Events of this type run a programme of talks, speakers and rooms. Switch it off for "
        "a simple event such as a webinar: its events leave the Agenda, Speakers and Rooms tabs "
        "and the page's programme out (each event can still switch it back on).",
    )

    events = OneToMany(related_model="Event", related_name="event_type", description="Events")
