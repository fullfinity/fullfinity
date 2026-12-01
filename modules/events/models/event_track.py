# SPDX-License-Identifier: Apache-2.0
from datetime import timedelta

from fullfinity.engine.base import *

SESSION_TYPES = ["Keynote", "Talk", "Workshop", "Panel", "Break"]


class EventTrack(Model):
    """A single agenda session — a talk, workshop, keynote, panel or break.

    Scheduled into a room, delivered by one or more speakers, and planned on a
    kanban board of stages. ``is_published`` controls whether it shows on the
    public agenda.
    """

    _verbose_name = "Talk"
    _name_field = "name"
    _track = True
    _order_by = ["date_begin ASC", "sequence ASC", "id ASC"]
    _collaborate = True

    event = ManyToOne("Event", related_name="tracks", on_delete="CASCADE", required=True, description="Event")
    name = Char(max_length=255, required=True, description="Title")
    abstract = Text(description="Abstract")
    session_type = Selection(choices=SESSION_TYPES, default="Talk", description="Type")

    room = ManyToOne(
        "EventRoom", related_name="tracks", on_delete="SET NULL", description="Room",
        # A session is held in one of ITS event's rooms — another event's rooms are
        # somewhere else entirely.
        filter="Q(event=event)",
    )
    stage = ManyToOne("EventStage", related_name="tracks", on_delete="SET NULL", description="Stage")
    speakers = ManyToMany("EventSpeaker", through="EventTrackSpeaker", related_name="tracks", description="Speakers", filter="Q(event=event)")

    date_begin = Datetime(description="Start")
    duration = Float(default=1.0, description="Duration (hours)")
    date_end = Datetime(calculate="_compute_date_end", store=True, description="End")

    sequence = Integer(default=10, description="Sequence")
    is_published = Boolean(default=False, description="Published", hint="Show this session on the public agenda.")

    async def create(cls, records):
        # Land new tracks in the default stage when none is chosen.
        default_stage = await get_model("EventStage").filter(is_default=True).order_by("sequence ASC").first()
        for record in records:
            if not record.get("stage") and default_stage:
                record["stage"] = default_stage.id
        return await super().create(records)

    @Model.calculate("date_begin", "duration")
    async def _compute_date_end(self):
        for track in self:
            if track.date_begin and track.duration:
                track.date_end = track.date_begin + timedelta(hours=track.duration)
            else:
                track.date_end = track.date_begin

    async def action_publish(self):
        for track in self:
            track.is_published = True
        await self.save()


class EventTrackSpeaker(Model):
    """M2M through table for EventTrack <-> EventSpeaker."""

    _verbose_name = "Talk Speaker"

    track = ManyToOne("EventTrack", related_name="track_speaker_links", on_delete="CASCADE", required=True)
    speaker = ManyToOne("EventSpeaker", related_name="speaker_track_links", on_delete="CASCADE", required=True)
