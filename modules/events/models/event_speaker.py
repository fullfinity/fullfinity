# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EventSpeaker(Model):
    """A speaker presenting at an event.

    A thin per-event presentation profile that optionally references a ``Contact``
    for identity. Identity (name/email) belongs on the Contact — a speaker is
    often also a customer or attendee, and deduping there keeps one source of
    truth — while the public bio, headshot, sort order and social handles are
    event-specific and live here so they never pollute the global Contact.
    """

    _verbose_name = "Speaker"
    _name_field = "name"
    _order_by = ["sequence ASC", "name ASC"]
    _track = True
    _collaborate = True
    _follow_fields = ["contact"]

    event = ManyToOne("Event", related_name="speakers", on_delete="CASCADE", required=True, description="Event")
    contact = ManyToOne(
        "Contact",
        related_name="speaker_profiles",
        on_delete="SET NULL",
        description="Contact",
        filter="Q(entity_type='Person')",
    )

    # Identity is prefilled from the linked contact where the profile leaves it blank
    # (compute_from_contact); what the profile states stands.
    name = Char(
        max_length=255, required=True, description="Name",
        calculate="compute_from_contact", store=True, readonly=False,
    )
    job_title = Char(max_length=255, description="Title")
    company_name = Char(max_length=255, description="Company")
    email = Char(
        max_length=255, description="Email",
        calculate="compute_from_contact", store=True, readonly=False,
    )
    phone = Char(
        max_length=150, phone=True, description="Phone",
        calculate="compute_from_contact", store=True, readonly=False,
    )

    bio = Text(description="Bio")
    photo = File(description="Photo", public=True)

    website = Char(url=True, max_length=1024, description="Website")
    twitter = Char(max_length=255, description="Twitter / X")
    linkedin = Char(url=True, max_length=1024, description="LinkedIn")

    sequence = Integer(default=10, description="Sequence")

    tracks = ManyToMany("EventTrack", through="EventTrackSpeaker", related_name="speakers", description="Talks")

    @Model.calculate("contact")
    async def compute_from_contact(self):
        """Prefill identity from the linked contact where the profile is blank — on a
        speaker added through the API or an import as much as on the form."""
        await self.fetch_related("contact")
        for record in self:
            contact = record.contact
            record.name = record.name or (contact.name if contact else record.name)
            record.email = record.email or (contact.email if contact else record.email)
            record.phone = record.phone or (contact.phone if contact else record.phone)
