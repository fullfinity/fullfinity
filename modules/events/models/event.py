# SPDX-License-Identifier: Apache-2.0
import logging
import re

from fullfinity.engine.base import *
from fullfinity.modules.core.timezones import TIMEZONE_CHOICES

logger = logging.getLogger(__name__)

EVENT_STATES = ["Draft", "Published", "Ongoing", "Done", "Cancelled"]
EVENT_MODES = ["On-site", "Online", "Hybrid"]

# Registration states that occupy a seat (a Draft registration holds a seat while
# its payment is pending; a Cancelled one releases it).
SEAT_HOLDING_STATES = ["Draft", "Confirmed", "Attended"]


class Event(Model):
    """A scheduled event — a conference, webinar or meetup — that people register
    to attend.

    Owns the whole event surface: ticket tiers, registrations, and (for
    conferences) an agenda of tracks in rooms delivered by speakers. An event is
    ``On-site``, ``Online`` or ``Hybrid``; online/hybrid events carry a
    ``online_join_url`` revealed only to confirmed attendees. Seat capacity is
    enforced in exactly one place — :meth:`reserve_seats` — so every path
    (backend, wizard, public registration, paid purchase) is guarded identically.
    """

    _verbose_name = "Event"
    _name_field = "name"
    _collaborate = True
    _track = True
    _order_by = ["date_begin DESC"]
    # A published or running event is still being arranged (venue, times, seats), so it stays
    # open. An ended event is a record of what happened: when, where, how many seats — only
    # how its page reads (subtitle, description, cover) can still be touched up. A cancelled
    # one is reset to Draft before it is changed, which is the button its form offers.
    _controlled_edits = [
        {
            "rows": True,
            "id": "done",
            "condition": "Q(state='Done')",
            "exclusions": ["state", "subtitle", "description", "image"],
            "message": "This event has ended, so its details are part of the record.",
        },
        {
            "rows": True,
            "id": "cancelled",
            "condition": "Q(state='Cancelled')",
            "exclusions": ["state"],
            "message": "This event is cancelled. Reset it to draft to change it.",
        },
    ]

    name = Char(max_length=255, required=True, index=True, description="Title")
    # Made from the title unless somebody gives one (compute_slug).
    slug = Char(
        max_length=255, unique=True, required=True, description="URL Slug",
        calculate="compute_slug", store=True, readonly=False,
    )
    subtitle = Char(max_length=255, description="Subtitle", track=False)
    description = Text(description="Description")
    image = File(description="Cover Image", public=True)

    state = Selection(choices=EVENT_STATES, default="Draft", required=True, description="Status")
    # mode, timezone and capacity come from the event type when one is picked
    # (compute_from_event_type); the defaults are what an event without a type starts with.
    mode = Selection(
        choices=EVENT_MODES, default="On-site", required=True, description="Mode",
        hint="On-site: a physical venue.\nOnline: virtual only.\nHybrid: both.",
        calculate="compute_from_event_type", store=True, readonly=False,
    )

    date_begin = Datetime(required=True, description="Start")
    date_end = Datetime(required=True, description="End")
    timezone = Selection(
        choices=TIMEZONE_CHOICES, description="Timezone",
        default=lambda self: self._default_timezone(),
        hint="The zone the event's times are announced in.",
        calculate="compute_from_event_type", store=True, readonly=False,
    )

    online_join_url = Char(url=True,
        max_length=1024, description="Join URL",
        hint="The livestream / meeting link. Revealed only to confirmed attendees of online or hybrid events.",
    )
    location = Char(max_length=255, description="Venue")
    venue_address = Text(description="Venue Address")

    event_type = ManyToOne("EventType", related_name="events", on_delete="SET NULL", description="Event Type")
    organizer = ManyToOne(
        "User",
        related_name="organized_events",
        on_delete="SET NULL",
        description="Organizer",
        filter="Q(groups__identifier='core_internal')",
    )
    company = ManyToOne(
        "Company", related_name="events", on_delete="CASCADE", required=True,
        default=lambda self: get_user_company(self), description="Company",
    )
    tags = ManyToMany("EventTag", through="EventEventTag", related_name="events", description="Tags")

    # Capacity
    # The Events settings' "Limit Seats by Default" and "Auto-confirm Free Registrations"
    # are what an event without a type starts with (a type's own values win) — applied in
    # _default_get(): a Boolean's `default` must be a plain value.
    seats_limited = Boolean(
        default=False, description="Limit Seats",
        calculate="compute_from_event_type", store=True, readonly=False,
    )
    seats_max = Integer(
        description="Maximum Seats", hint="0 means unlimited.",
        calculate="compute_from_event_type", store=True, readonly=False,
    )
    auto_confirm = Boolean(
        default=True, description="Auto-confirm Registrations",
        hint="Confirm free registrations immediately instead of leaving them in Draft.",
        calculate="compute_from_event_type", store=True, readonly=False,
    )

    has_agenda = Boolean(
        default=True, description="Has Agenda",
        hint="A programme of talks, speakers and rooms, shown on the event page. Switch it off "
        "for an event without one: its Agenda, Speakers and Rooms tabs and its page's programme go.",
        calculate="compute_has_agenda", store=True, readonly=False,
    )

    # Structure
    tickets = OneToMany(related_model="EventTicket", related_name="event", description="Tickets", clone=True)
    registrations = OneToMany(related_model="Registration", related_name="event", description="Registrations")
    tracks = OneToMany(related_model="EventTrack", related_name="event", description="Agenda", clone=True)
    speakers = OneToMany(related_model="EventSpeaker", related_name="event", description="Speakers", clone=True)
    rooms = OneToMany(related_model="EventRoom", related_name="event", description="Rooms", clone=True)

    # Rolled-up seat stats (stored so List/Kanban/dashboards read them cheaply). Three
    # counts over one relation share a single grouped query; availability is then
    # arithmetic against the event's own capacity, with no registration row fetched.
    seats_reserved = Integer(
        default=0, aggregate=Count("registrations", filter=Q(state__in=SEAT_HOLDING_STATES)),
        store=True, description="Reserved",
    )
    seats_taken = Integer(
        default=0, aggregate=Count("registrations", filter=Q(state__in=["Confirmed", "Attended"])),
        store=True, description="Confirmed",
    )
    registration_count = Integer(
        default=0, aggregate=Count("registrations"), store=True, description="Registrations"
    )
    seats_available = Integer(default=0, calculate="_compute_seats_available", store=True, description="Available")

    @Model.calculate("name")
    async def compute_slug(self):
        """The title as a URL, for an event created without one. A slug somebody set stands
        when the title changes — links already shared keep working."""
        for record in self:
            record.slug = record.slug or _slugify(record.name)

    @Model.calculate("event_type")
    async def compute_from_event_type(self):
        """The type's defaults, on however the event is created; each stays editable. An
        event without a type keeps its own."""
        await self.fetch_related("event_type")
        for record in self:
            event_type = record.event_type
            if not event_type:
                record.mode = record.mode
                record.timezone = record.timezone
                record.seats_limited = record.seats_limited
                record.seats_max = record.seats_max
                record.auto_confirm = record.auto_confirm
                continue
            record.mode = event_type.default_mode or record.mode
            record.timezone = event_type.default_timezone or record.timezone
            record.seats_limited = event_type.seats_limited
            record.seats_max = event_type.default_seats_max or record.seats_max
            record.auto_confirm = event_type.auto_confirm

    @Model.calculate("event_type", "tracks", "speakers", "rooms")
    async def compute_has_agenda(self):
        """The type's Has Agenda, on however the event is created; editable. An event that
        already has a programme keeps it shown — switching it off hides that work, which is
        the organiser's call to make on the event, never a side effect of picking a type."""
        await self.fetch_related("event_type", "tracks", "speakers", "rooms")
        for record in self:
            if record.event_type:
                record.has_agenda = record.event_type.has_agenda or bool(
                    record.tracks or record.speakers or record.rooms
                )
            else:
                record.has_agenda = record.has_agenda

    @Model.calculate("seats_reserved", "seats_limited", "seats_max")
    async def _compute_seats_available(self):
        for event in self:
            if event.seats_limited and event.seats_max:
                event.seats_available = max(0, event.seats_max - event.seats_reserved)
            else:
                event.seats_available = 0

    @Model.validate("slug")
    async def validate_slug(self):
        if self.slug and not _is_valid_slug(self.slug):
            raise UserError("Slug must contain only lowercase letters, numbers, and hyphens")

    @Model.validate("date_begin", "date_end")
    async def validate_dates(self):
        if self.date_begin and self.date_end and self.date_end < self.date_begin:
            raise UserError("The event's end must be on or after its start.")

    def announce_zone(self):
        """The zone this event's times are announced in, as a ZoneInfo (None reads as UTC).

        An in-person event starts at 9:00 where it happens, whoever is reading — so its times
        are shown in this zone, labelled, not converted into the reader's own clock.
        """
        from fullfinity.engine.locale_format import resolve_timezone

        return resolve_timezone(self.timezone)

    def display_zone(self, reader_zone):
        """(zone, labelled) to show this event's times in, for a reader in `reader_zone`.

        On-site and hybrid: the event's own zone, labelled ("9:00 CET") — that is when it
        starts in the room. Online: the reader's own clock, since there is no room; their zone
        needs no label. A reader whose zone is unknown gets the announced zone, labelled.
        """
        if self.mode == "Online" and reader_zone is not None:
            return reader_zone, False
        return self.announce_zone(), True

    async def _setting_defaults(cls):
        """What the Events settings say a new event starts with. Without them the two
        settings were shown on the form and read by nothing."""
        Configuration = get_model("Configuration")
        limited = await Configuration.get_config("events_seats_limited")
        confirm = await Configuration.get_config("events_auto_confirm")
        return {
            "seats_limited": bool(limited) if limited is not None else False,
            "auto_confirm": bool(confirm) if confirm is not None else True,
        }

    async def _default_get(cls, context: dict = None) -> dict:
        # Both create() and the new-event form fill a field the caller left out from here
        # (a DEFAULT, never an override); an event type's own values still win.
        defaults = await super()._default_get(context or {})
        for key, value in (await cls._setting_defaults()).items():
            defaults.setdefault(key, value)
        return defaults

    async def _default_timezone(self):
        """The Events setting when one is configured, else the organiser's own timezone —
        a new event is announced in the zone of whoever is creating it, not in UTC."""
        configured = await get_model("Configuration").get_config("events_default_timezone")
        if configured:
            return configured
        user = await get_current_user(self)
        return user.timezone if user else "UTC"

    # ------------------------------------------------------------------ capacity
    async def reserve_seats(self, count=1, ticket=None):
        """Claim ``count`` seats, raising if the event or ticket tier is sold out.

        The single capacity guard for every registration path. It locks the event
        row (``SELECT … FOR UPDATE``) before re-counting seats from the database,
        so two concurrent registrations can never both slip past a stale count and
        oversell. Call it *before* creating the registration(s); the lock is held
        until the surrounding transaction commits.
        """
        Event = get_model("Event")
        Registration = get_model("Registration")
        # Acquire the row lock; serialises concurrent reservations on this event.
        locked = await Event.filter(id=self.id).select_for_update().first()
        if locked is None:
            raise MissingError("Event not found")

        if locked.seats_limited and locked.seats_max:
            reserved = await Registration.filter(
                event=locked.id, state__in=SEAT_HOLDING_STATES,
            ).count()
            if reserved + count > locked.seats_max:
                raise UserError(t("'{name}' is sold out.", name=locked.name))

        if ticket is not None and ticket.seats_max:
            ticket_reserved = await Registration.filter(
                ticket=ticket.id, state__in=SEAT_HOLDING_STATES,
            ).count()
            if ticket_reserved + count > ticket.seats_max:
                raise UserError(t("The '{name}' ticket is sold out.", name=ticket.name))

    # ------------------------------------------------------------------ actions
    async def action_publish(self):
        for event in self:
            event.state = "Published"
        await self.save()

    async def action_set_ongoing(self):
        for event in self:
            event.state = "Ongoing"
        await self.save()

    async def action_mark_done(self):
        for event in self:
            event.state = "Done"
        await self.save()

    async def action_cancel(self):
        """Cancel the event — and everything still hanging on it.

        It comes off the website; every registration that has not checked in is cancelled,
        which frees its seat; paid tickets are settled (`_settle_cancelled_registrations`);
        and each attendee is emailed, told whether their ticket was refunded. Attended
        registrations stay: those people were there. Returns what happened, counted.
        """
        Registration = get_model("Registration")
        for event in self:
            event.state = "Cancelled"
        await self.save()
        cancelled = notified = refunded = pending = 0
        for event in self:
            registrations = await Registration.filter(
                event=event.id, state__in=["Draft", "Confirmed"],
            ).all()
            if not registrations:
                continue
            settlement = await event._settle_cancelled_registrations(registrations)
            await Registration.update(registrations, state="Cancelled")
            cancelled += len(registrations)
            refunded += sum(1 for outcome in settlement.values() if outcome == "Refunded")
            pending += sum(1 for outcome in settlement.values() if outcome == "Pending")
            notified += await event._notify_cancelled(registrations, settlement)
        return _cancel_report(cancelled, notified, refunded, pending)

    async def _settle_cancelled_registrations(self, registrations):
        """Settle the money behind registrations an event cancellation is about to cancel.

        Returns ``{registration_id: "Refunded" | "Pending"}`` for the PAID ones — refunded
        now, or left for someone to refund (who is then given an activity to do it). A
        registration absent from the result was free. Base events sells nothing, so nothing
        here is paid; the ticket-selling bridge overrides this.
        """
        return {}

    async def _notify_cancelled(self, registrations, settlement):
        """Email each cancelled attendee that the event is off, with a calendar file taking it
        off their calendar and a line on their refund. Returns how many were emailed."""
        if await get_model("Configuration").get_config("events_send_confirmation") is False:
            return 0
        reachable = [reg for reg in registrations if reg.attendee_email]
        if not reachable:
            return 0
        with elevate():
            template = await get_model("EmailTemplate").filter(identifier="event_cancellation_email").first()
            if template is None:
                logger.warning("events: the event cancellation template is missing; nobody was told.")
                return 0
            for reg in reachable:
                await reg._email_attendee(template, "CANCEL", {"refund": settlement.get(reg.id, "")})
        return len(reachable)

    async def action_draft(self):
        for event in self:
            event.state = "Draft"
        await self.save()

    async def action_view_registrations(self):
        return await get_action(
            identifier="registrations_action",
            global_filter=f"Q(event={self.id})",
            ctx={"default_event": self.id},
        )

    async def action_check_in(self):
        return await get_action(
            identifier="event_checkin_action",
            global_filter=f"Q(event={self.id}) & Q(state__in=['Confirmed','Attended'])",
            ctx={"default_event": self.id},
        )

    async def action_register_attendees(self):
        """Open the bulk-registration wizard for this event."""
        return {
            "type": "wizard",
            "model": "EventRegisterWizard",
            "title": "Register Attendees",
            "ctx": {"active_id": self.id, "default_event": self.id},
        }

    async def action_print_badges(self):
        """Print every badge for this event in one PDF — the pre-registration desk job.

        Cancelled registrations are left out (they hold no seat); a Draft is included,
        because an unpaid seat still shows up and is settled at the desk.
        """
        Registration = get_model("Registration")
        registrations = await Registration.filter(
            event=self.id, state__in=["Draft", "Confirmed", "Attended"],
        ).order_by("attendee_name ASC").all()
        if not registrations:
            raise UserError("Nobody is registered for this event yet.")
        return await Registration._badge_report_action([reg.id for reg in registrations])

    async def action_scan_badges(self):
        """Open the kiosk scan box to check attendees in by badge."""
        return {
            "type": "wizard",
            "model": "EventCheckinWizard",
            "title": "Check In",
            "ctx": {"default_event": self.id},
        }


def _slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def _is_valid_slug(slug):
    return bool(re.match(r"^[a-z0-9]+(?:-[a-z0-9]+)*$", slug))


def _cancel_report(cancelled, notified, refunded, pending):
    """The toast after cancelling events: what happened to their registrations, counted."""
    if not cancelled:
        return {"type": "notify", "color": "green", "message": t("Event cancelled. It had no open registrations.")}
    parts = [
        t_plural("Event cancelled: {count} registration cancelled.",
                 "Event cancelled: {count} registrations cancelled.", count=cancelled),
        t_plural("{count} attendee emailed.", "{count} attendees emailed.", count=notified),
    ]
    if refunded:
        parts.append(t_plural("{count} ticket refunded.", "{count} tickets refunded.", count=refunded))
    if pending:
        parts.append(t_plural(
            "{count} paid ticket still to refund — see the activity on its order.",
            "{count} paid tickets still to refund — see the activities on their orders.", count=pending,
        ))
    return {"type": "notify", "color": "orange" if pending else "green", "message": " ".join(parts)}
