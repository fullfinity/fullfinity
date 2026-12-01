# SPDX-License-Identifier: Apache-2.0
import base64
import logging
import secrets
from datetime import datetime

from fullfinity.engine.locale_format import format_date, reader_locale_tag

from fullfinity.engine.base import *
from fullfinity.modules.core.ics import build_ics

logger = logging.getLogger(__name__)

REGISTRATION_STATES = ["Draft", "Confirmed", "Attended", "Cancelled"]
REGISTRATION_SOURCES = ["Website", "Backend", "Purchased", "Imported"]


def _fk_id(value):
    """The id of a relational create-value, whether it's an id (API) or a
    resolved record (seed/demo import)."""
    if value is None or isinstance(value, int):
        return value
    return value.id


class Registration(Model):
    """One attendee's registration for one event on one ticket tier.

    ``Draft`` holds a seat (a payment is pending); free registrations auto-confirm
    to ``Confirmed``; on-site check-in moves it to ``Attended``. The attendee is a
    ``Contact`` — the same shape for an external guest or an internal employee.
    Name/email/phone are snapshotted so a badge prints what was registered even if
    the contact is later edited.
    """

    _verbose_name = "Registration"
    _name_field = "name"
    _order_by = ["registered_on DESC"]
    _track = True
    # An attended registration records who was there, on which ticket; a cancelled one
    # records who gave up their seat. Neither is edited — a cancelled one is confirmed again
    # first. The check-in stamps move with Undo Check-in (in the same write that takes the
    # state back, judged against Attended), and cancelling clears the confirmation stamp after
    # the state has already moved, so those stay writable.
    _controlled_edits = [{
        "id": "closed",
        "condition": "Q(state__in=['Attended', 'Cancelled'])",
        "exclusions": ["state", "checked_in", "checked_in_on", "confirmation_sent_on"],
        "message": "This registration is checked in or cancelled. Undo the check-in or confirm it again to change it.",
    }]

    name = Char(max_length=255, calculate="_compute_name", store=True, description="Name")
    event = ManyToOne("Event", related_name="registrations", on_delete="CASCADE", required=True, description="Event")
    ticket = ManyToOne(
        "EventTicket", related_name="registrations", on_delete="SET NULL", description="Ticket",
        # A ticket belongs to one event, and an attendee registers for one event.
        filter="Q(event=event)",
    )
    attendee = ManyToOne(
        "Contact",
        related_name="event_registrations",
        on_delete="CASCADE",
        required=True,
        description="Attendee",
        filter="Q(entity_type='Person')",
    )

    attendee_name = Char(max_length=255, description="Attendee Name", searchable=True)
    attendee_email = Char(max_length=255, description="Email")
    attendee_phone = Char(max_length=150, phone=True, description="Phone")

    state = Selection(choices=REGISTRATION_STATES, default="Draft", required=True, description="Status")
    source = Selection(choices=REGISTRATION_SOURCES, default="Backend", description="Source")
    registered_on = Datetime(default=lambda self: utc_now(), description="Registered On")

    checked_in = Boolean(default=False, description="Checked In")
    checked_in_on = Datetime(description="Checked In On")

    public_token = Char(max_length=64, index=True, description="Badge Token", searchable=True)
    confirmation_sent_on = Datetime(
        description="Confirmation Emailed",
        hint="When the attendee was emailed their confirmation. Empty when none was sent — "
        "no email address, an imported registration, or confirmations switched off in Events settings.",
    )

    company = ManyToOne(
        "Company", related_name="event_registrations", on_delete="CASCADE", required=True,
        default=lambda self: get_user_company(self), description="Company",
    )

    async def create(cls, records):
        Event = get_model("Event")
        EventTicket = get_model("EventTicket")
        Contact = get_model("Contact")
        for record in records:
            if not record.get("public_token"):
                record["public_token"] = secrets.token_urlsafe(24)
            # A relational value may arrive as an id (API) or a resolved record
            # (seed/demo import); normalise to an id either way.
            attendee_id = _fk_id(record.get("attendee"))
            event_id = _fk_id(record.get("event"))
            ticket_id = _fk_id(record.get("ticket"))
            # Snapshot the attendee's contact details onto the registration.
            if attendee_id and not record.get("attendee_name"):
                contact = await Contact.filter(id=attendee_id).first()
                if contact:
                    record["attendee_name"] = contact.name
                    if not record.get("attendee_email"):
                        record["attendee_email"] = contact.email
                    if not record.get("attendee_phone"):
                        record["attendee_phone"] = contact.phone
            # Capacity guard — the single seat-reservation seam. A Cancelled
            # registration never holds a seat, so skip the check for it.
            if event_id and record.get("state") != "Cancelled":
                event = await Event.filter(id=event_id).first()
                if event:
                    ticket = await EventTicket.filter(id=ticket_id).first() if ticket_id else None
                    await event.reserve_seats(1, ticket)
        result = await super().create(records)
        await cls._send_confirmations(list(result))
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        state = vals.get("state")
        if state == "Confirmed":
            await cls._send_confirmations(list(records))
        elif state == "Cancelled":
            # A registration confirmed again after a cancellation is told again.
            told = [reg for reg in records if reg.confirmation_sent_on]
            if told:
                await super().update(told, confirmation_sent_on=None)
        return result

    # ------------------------------------------------------------- attendee emails
    async def _send_confirmations(cls, registrations):
        """Email each newly confirmed attendee their confirmation — once per confirmation.

        Every path that confirms a registration ends here: the website form, a paid order,
        Register Attendees, the Confirm button. An imported registration is history being
        loaded, never news to its attendee, so it is not emailed. Returns how many were sent.
        """
        due = [
            reg for reg in registrations
            if reg.state == "Confirmed" and not reg.confirmation_sent_on
            and reg.source != "Imported" and reg.attendee_email
        ]
        if not due:
            return 0
        if await get_model("Configuration").get_config("events_send_confirmation") is False:
            return 0
        sent = []
        # Elevated: whoever confirms a registration (a website visitor, a shop order) sends
        # the business's own system email, which they need not be able to read themselves.
        with elevate():
            template = await get_model("EmailTemplate").filter(
                identifier="event_registration_confirmation_email",
            ).first()
            if template is None:
                logger.warning("events: the registration confirmation template is missing; nothing sent.")
                return 0
            for reg in due:
                await reg._email_attendee(template, "PUBLISH")
                sent.append(reg.id)
            await get_model("Registration").filter(id__in=sent).update(confirmation_sent_on=utc_now())
        return len(sent)

    async def _email_attendee(self, template, method, extra_context=None):
        """One email to this attendee, in their own language, with the event as a calendar
        file: added to their calendar (``PUBLISH``) or taken off it (``CANCEL``)."""
        from fullfinity.engine.jinja_filters import get_contact_language_settings, get_language_locale
        from fullfinity.engine.locale_format import format_datetime

        await self.fetch_related("event", "ticket", "attendee", "company")
        event = self.event
        contact = self.attendee
        language_id = None
        if contact:
            _date_format, language_id = await get_contact_language_settings(env_ctx.get(), contact.id)
        locale_code, _direction = await get_language_locale(env_ctx.get(), language_id=language_id)
        # The event's own clock, labelled ("Sat 12 Dec 2026, 09:00 CET"): an attendee's zone is
        # not on record, and an in-person start is when it starts in the room.
        zone = event.announce_zone()

        def when(value):
            return format_datetime(value, locale_code, tz=zone, date_style="full", with_zone=True) if value else ""

        base_url = await get_base_url()
        in_person = event.mode in ("On-site", "Hybrid")
        join_url = ""
        if (event.mode in ("Online", "Hybrid") and event.online_join_url and self.state == "Confirmed"
                and await get_model("Configuration").get_config("events_send_join_url") is not False):
            join_url = event.online_join_url
        context = {
            "attendee_name": self.attendee_name or (contact.name if contact else ""),
            "event_name": event.name or "",
            "starts": when(event.date_begin),
            "ends": when(event.date_end),
            "venue": (event.location or "") if in_person else "",
            "venue_address": (event.venue_address or "") if in_person else "",
            "join_url": join_url,
            "ticket_name": self.ticket.name if self.ticket else "",
            "badge_url": f"{base_url}/events/badge/{self.public_token}",
            "event_url": f"{base_url}/events/{event.slug}" if event.slug and event.state in ("Published", "Ongoing") else "",
            **(extra_context or {}),
        }
        rendered = await template.render_template(
            template, "Registration", self.id, extra_context=context, recipient=contact,
        )
        ics = build_ics(
            method=method,
            # One UID per registration — random, so two installs' "event 5" never collide in
            # one attendee's calendar — and a cancellation outranks the confirmation it undoes.
            uid=f"registration-{self.public_token}@fullfinity",
            sequence=1 if method == "CANCEL" else 0,
            start=event.date_begin,
            end=event.date_end,
            summary=event.name or "",
            description=event.subtitle or "",
            location=(event.location or "") if in_person else join_url,
            url=join_url or context["event_url"],
        )
        attachment = (await get_model("Attachment").create(
            name="cancel.ics" if method == "CANCEL" else "event.ics",
            base64=base64.b64encode(ics.encode("utf-8")).decode("ascii"),
        ))[0]
        await get_model("Message").queue_email(
            author=None,
            contact_emails=[self.attendee_email],
            subject=rendered["subject"],
            body=rendered["content"],
            attachments=[attachment],
            layout="Branded",
            company=self.company,
            contacts=[contact] if contact else None,
            model="Registration",
            document=self.id,
        )

    @Model.calculate("attendee", "event", "attendee_name")
    async def _compute_name(self):
        for reg in self:
            who = reg.attendee_name
            if not who:
                who = reg.attendee.name if reg.attendee else ""
            event = reg.event.name if reg.event else ""
            reg.name = f"{who} — {event}".strip(" —")

    # ------------------------------------------------------------------ actions
    async def action_confirm(self):
        for reg in self:
            if reg.state in ("Confirmed", "Attended"):
                continue
            # A Draft already holds its seat; re-check only when moving up from
            # Cancelled (which had released it).
            if reg.state == "Cancelled":
                await reg.fetch_related("event", "ticket")
                if reg.event:
                    await reg.event.reserve_seats(1, reg.ticket)
            reg.state = "Confirmed"
        await self.save()

    async def action_cancel(self):
        for reg in self:
            reg.state = "Cancelled"
        await self.save()

    async def action_check_in(self):
        for reg in self:
            if reg.state == "Cancelled":
                raise UserError("A cancelled registration cannot be checked in.")
            reg.state = "Attended"
            reg.checked_in = True
            reg.checked_in_on = utc_now()
        await self.save()

    async def action_undo_check_in(self):
        for reg in self:
            reg.checked_in = False
            reg.checked_in_on = None
            if reg.state == "Attended":
                reg.state = "Confirmed"
        await self.save()

    async def action_print_badge(self):
        """Print this attendee's lanyard badge, through the company's Badge Template.

        The Print menu already prints any report bound to this model; this button is
        what makes the *configured* template the one a badge comes out of — swap the
        setting and every Print Badge follows, including the whole-event run behind
        Event.action_print_badges.
        """
        if self.state == "Cancelled":
            raise UserError("A cancelled registration has no badge.")
        return await get_model("Registration")._badge_report_action([self.id])

    async def _badge_report_action(cls, registration_ids):
        """A print directive for `registration_ids`, one page per badge.

        The template is the company's Badge Template setting — a blank setting RESOLVES
        to the badge this module ships (the resolver on the field), so a fresh install
        prints without anyone visiting Settings.
        """
        if not registration_ids:
            raise UserError("There is nobody to print a badge for.")
        report_id = await get_model("Configuration").get_config("events_badge_report")
        report = await get_model("ReportAction").filter(id=report_id).first() if report_id else None
        if report is None:
            raise UserError("The badge template is missing. Update the Events app to restore it.")
        return {
            "type": "report",
            "report_id": report.id,
            "model": "Registration",
            "instance_ids": list(registration_ids),
        }

    async def report_badge_data(self):
        """Extra data merged (under ``report.*``) into the printed badge template.

        The QR itself is drawn by the template's `qr()` global from ``public_token`` —
        the exact string the Scan Badges box matches on, so a scan checks the attendee
        in with no typing and no URL round-trip.
        """
        await self.fetch_related("event", "ticket", "attendee")
        event = self.event
        org = ""
        if self.attendee:
            await self.attendee.fetch_related("parent")
            org = self.attendee.parent.name if self.attendee.parent else ""
        return {
            "event_name": event.name if event else "",
            # The day the event happens WHERE it happens: a 9:00 Sydney keynote is the 11th on
            # the badge even though it is still the 10th in UTC.
            "event_date": (
                format_date(event.date_begin, reader_locale_tag(), event.announce_zone())
                if event and event.date_begin else ""
            ),
            "location": (event.location if event else "") or "",
            "ticket": self.ticket.name if self.ticket else "",
            "attendee_org": org,
            "reference": f"#{self.id}",
        }

    async def action_send_join_url(self):
        """Email the event's join link — only for confirmed attendees of an
        online/hybrid event, and only when enabled in Configuration."""
        enabled = await get_model("Configuration").get_config("events_send_join_url")
        if enabled is False:
            raise UserError("Emailing join links is disabled in Events settings.")
        sent = 0
        for reg in self:
            if reg.state not in ("Confirmed", "Attended"):
                raise UserError("Only confirmed attendees can be sent the join link.")
            await reg.fetch_related("event", "company")
            event = reg.event
            if not event or event.mode not in ("Online", "Hybrid") or not event.online_join_url:
                raise UserError("This event has no online join link.")
            # Said, not skipped: a registration without an address used to "send" nothing
            # in silence, so the attendee never got the link and nobody knew.
            if not reg.attendee_email:
                raise UserError(t("{name} has no email address to send the join link to.",
                                  name=reg.attendee_name or reg.name))
            await reg._send_join_email(event)
            sent += 1
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural("Join link sent to {count} attendee.",
                                "Join link sent to {count} attendees.", count=sent),
        }

    async def _send_join_email(self, event):
        """Send the join link to this registration's attendee email."""
        recipient = self.attendee_email
        if not recipient:
            return
        # Escaped: the attendee's name is whatever they typed into the public registration
        # form, and this HTML goes out under the company's name. The link keeps only a scheme
        # that opens a page (see `safe_url`).
        from markupsafe import Markup

        from fullfinity.engine.jinja_filters import safe_url

        join_url = safe_url(event.online_join_url)
        body = Markup(
            "<p>Hello {name},</p>"
            "<p>Here is your link to join <strong>{event}</strong>:</p>"
            '<p><a href="{url}">{url}</a></p>'
        ).format(name=self.attendee_name or "there", event=event.name, url=join_url)
        await get_model("OutgoingMailServer").send_email(
            author=None,
            contact_emails=[recipient],
            subject=f"Your join link for {event.name}",
            body=str(body),
            attachments=[],
            tracking_identifier=f"event_join_{self.id}",
            layout="Branded",
            company=self.company,
        )
