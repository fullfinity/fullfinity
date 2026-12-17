# SPDX-License-Identifier: Apache-2.0
"""Public events surface — a listing, a per-event page with agenda/speakers/
tickets, a free-registration endpoint, and a printable badge.

Server-rendered on the website-independent public shell (``__inherit__ = "web"``)
and interactive via the ``EventRegistration`` island. Every read/write runs under
``elevate()`` because the visitor is usually anonymous; the server re-validates
capacity and the public-registration toggle — it never trusts the client.

The join URL of an online/hybrid event is revealed **only** to a visitor whose
Contact holds a Confirmed/Attended registration for that event.

Paid tickets: the base module registers no product/cart. The
``_public_ticket_data`` hook returns free tickets ready to register inline; the
``events_ecommerce`` bridge overrides it to attach a ``buy_url`` so paid tiers
route through the ordinary cart/checkout/payment flow.
"""

import os
from datetime import datetime

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.altcha import verify_solution
from fullfinity.engine.base import elevate, env_ctx, get_model, t, UserError
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.jinja_filters import install_translation_global, qr_data_uri, reader_locale
from fullfinity.engine.locale_format import format_date, format_datetime, format_time, zone_label
from fullfinity.engine.template_compiler import currency_display_dict
from fullfinity.engine.utils import utc_now
from fullfinity.modules.core.tag_palette import tag_color

_template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates")
_env = install_translation_global(
    Environment(loader=FileSystemLoader(_template_dir), autoescape=True)
)


class EventController(Controller):
    __inherit__ = "web"

    # --------------------------------------------------------------- shell
    async def _events_shell(self, request: Request, path: str, name: str):
        self._current_request = request
        self._preview_mode = False
        self._draft_settings = None
        self._preview_theme_module_id = None
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result, None, None
        page = self._create_dynamic_page(name, meta_description=t("Events."))
        request_context = await self._get_request_context(request, path)
        render_context = await self._build_render_context(page, [], request_context)
        return page, request_context, render_context

    async def _events_render(self, request, template_name, page, request_context, render_context, **extra):
        render_context.update(extra)
        # Templates translate explicitly via the {{ t('…') }} global (in render_context).
        content = _env.get_template(template_name).render(**render_context)
        html = await self._render_page(page, [content], render_context)
        return await self._build_response(request, html, request_context)

    # --------------------------------------------------------------- helpers
    async def _events_current_contact(self):
        """The logged-in visitor's Contact, or None for anonymous."""
        env = env_ctx.get()
        user = env.user if env else None
        if not user or not user.id:
            return None
        await user.fetch_related("contact")
        return user.contact

    async def _public_ticket_data(self, event):
        """Public ticket rows for an event's page. Free tickets register inline;
        a paid ticket's ``buy_url`` comes from ``EventTicket.public_buy_url()`` —
        None in the base app, the shop page once ``events_ecommerce`` is on."""
        await event.fetch_related("tickets")
        now = utc_now()
        rows = []
        for ticket in sorted(event.tickets or [], key=lambda t: (t.sequence, t.id)):
            on_sale = ticket.is_on_sale(now)
            sold_out = bool(ticket.seats_max) and (ticket.seats_available) <= 0
            buy_url = None if ticket.is_free else await ticket.public_buy_url()
            await ticket.fetch_related("currency")
            rows.append({
                "id": ticket.id,
                "name": ticket.name,
                "description": ticket.description or "",
                "is_free": ticket.is_free,
                "price": ticket.price,
                # Symbol, position and decimals for formatMoney — a bare number read "199".
                "currency": currency_display_dict(ticket.currency) if ticket.currency else None,
                "seats_available": ticket.seats_available if ticket.seats_max else None,
                "sold_out": sold_out,
                "on_sale": on_sale,
                "buy_url": buy_url,
            })
        return rows

    async def _event_public_config(self, event, contact):
        """The props payload for the registration island + template context."""
        await event.fetch_related("tracks", "speakers", "rooms", "tickets")
        allow_public = await get_model("Configuration").get_config("events_allow_public_registration")
        show_join = await self._may_see_join_url(event, contact)
        return {
            "slug": event.slug,
            "name": event.name,
            "register_url": "/events/api/register",
            "allow_public_registration": allow_public is not False,
            "tickets": await self._public_ticket_data(event),
            "join_url": event.online_join_url if show_join else None,
            "is_online": event.mode in ("Online", "Hybrid"),
        }

    async def _may_see_join_url(self, event, contact):
        if event.mode not in ("Online", "Hybrid") or not event.online_join_url:
            return False
        if not contact:
            return False
        held = await get_model("Registration").filter(
            event=event.id, attendee=contact.id, state__in=["Confirmed", "Attended"],
        ).count()
        return held > 0

    def _published_agenda(self, event):
        tracks = [t for t in (event.tracks or []) if t.is_published]
        return sorted(tracks, key=lambda t: (t.date_begin or datetime.max, t.sequence, t.id))

    # --------------------------------------------------------------- listing
    @route("/events", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def events_list(self, request: Request):
        page, rc, ctx = await self._events_shell(request, "events", "Events")
        if rc is None:
            return page
        now = utc_now()
        with elevate():
            events = await get_model("Event").filter(
                state__in=["Published", "Ongoing"], date_end__gte=now,
            ).prefetch_related("tags").order_by("date_begin ASC").all()
            locale = reader_locale(ctx)
            cards = []
            for event in events:
                zone, labelled = event.display_zone(ctx.get("_timezone"))
                cards.append({
                    "name": event.name,
                    "subtitle": event.subtitle or "",
                    "slug": event.slug,
                    "mode": event.mode,
                    "date_begin": format_date(event.date_begin, locale, zone) if event.date_begin else "",
                    "location": event.location or ("Online" if event.mode == "Online" else ""),
                    "tags": [
                        {"name": tag.name, "color": tag_color(tag.color, tag.id)}
                        for tag in (event.tags or [])
                    ],
                    "url": f"/events/{event.slug}",
                    "has_image": bool(event.image),
                    "image_url": f"/filestore/view/{event.image}" if event.image else None,
                })
        return await self._events_render(request, "events_list.jinja", page, rc, ctx, events=cards)

    # --------------------------------------------------------------- detail
    @route("/events/{slug}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def event_detail(self, request: Request, slug: str):
        page, rc, ctx = await self._events_shell(request, f"events/{slug}", "Event")
        if rc is None:
            return page
        with elevate():
            event = await get_model("Event").filter(slug=slug).first()
            if not event or event.state not in ("Published", "Ongoing", "Done"):
                return await self._events_render(request, "event_invalid.jinja", page, rc, ctx)
            contact = await self._events_current_contact()
            config = await self._event_public_config(event, contact)
            # An event without an agenda (its Has Agenda off — a webinar, a meetup) shows no
            # programme and no speakers, whatever was once entered for it.
            agenda = self._published_agenda(event) if event.has_agenda else []
            speakers = sorted(event.speakers or [], key=lambda s: (s.sequence, s.name)) if event.has_agenda else []
            rooms = {r.id: r.name for r in (event.rooms or [])}
            # Every time on the page in one zone: the event's own (labelled) for an in-person
            # or hybrid event, the reader's own for an online one — see Event.display_zone.
            locale = reader_locale(ctx)
            zone, labelled = event.display_zone(ctx.get("_timezone"))
            agenda_rows = [{
                "name": t.name,
                "session_type": t.session_type,
                "abstract": t.abstract or "",
                "room": rooms.get(t.room_id, ""),
                "time": (
                    " ".join(filter(None, [
                        format_date(t.date_begin, locale, zone, "EEE"),
                        format_time(t.date_begin, locale, zone),
                        zone_label(t.date_begin, zone) if labelled else "",
                    ]))
                    if t.date_begin else ""
                ),
                "duration": t.duration,
            } for t in agenda]
            speaker_rows = [self._speaker_row(s) for s in speakers]
            view = {
                "name": event.name,
                "subtitle": event.subtitle or "",
                "description": event.description or "",
                "mode": event.mode,
                "date_begin": (
                    format_datetime(event.date_begin, locale, zone, "full", with_zone=labelled)
                    if event.date_begin else ""
                ),
                "date_end": (
                    format_datetime(event.date_end, locale, zone, "full", with_zone=labelled)
                    if event.date_end else ""
                ),
                "location": event.location or "",
                "venue_address": event.venue_address or "",
                "join_url": config["join_url"],
            }
        return await self._events_render(
            request, "event_detail.jinja", page, rc, ctx,
            event=view, agenda=agenda_rows, speakers=speaker_rows, register_config=config,
        )

    @staticmethod
    def _speaker_row(speaker):
        """One speaker on the public page: who they are, their photo and bio, and the links
        their profile gives (website, X, LinkedIn) — collected on the speaker's form for
        exactly this page."""
        twitter = (speaker.twitter or "").strip()
        if twitter and not twitter.startswith(("http://", "https://")):
            twitter = f"https://x.com/{twitter.lstrip('@')}"
        links = [
            {"label": label, "url": url}
            for label, url in (
                (t("Website"), (speaker.website or "").strip()),
                ("X", twitter),
                ("LinkedIn", (speaker.linkedin or "").strip()),
            )
            if url
        ]
        return {
            "name": speaker.name,
            "job_title": speaker.job_title or "",
            "company_name": speaker.company_name or "",
            "bio": speaker.bio or "",
            "has_photo": bool(speaker.photo),
            "photo_url": f"/filestore/view/{speaker.photo}" if speaker.photo else None,
            "links": links,
        }

    # --------------------------------------------------------------- free register
    @route("/events/api/register", methods=["POST"], auth="public")
    async def events_register(self, request: Request):
        body = await request.json()
        slug = (body.get("slug") or "").strip()
        ticket_id = body.get("ticket_id")
        name = (body.get("name") or "").strip()
        email = (body.get("email") or "").strip()
        phone = (body.get("phone") or "").strip()
        if not name or not email:
            raise UserError(t("Please enter your name and email."))
        # A registration writes a contact and holds a seat, so a script must not be able to
        # fire them off for free: the same single-use proof of work the contact form requires.
        if not verify_solution(body.get("altcha") or ""):
            raise UserError(t("Human verification failed. Please try again."))

        with elevate():
            allow = await get_model("Configuration").get_config("events_allow_public_registration")
            if allow is False:
                raise UserError(t("Online registration is closed for this event."))
            event = await get_model("Event").filter(slug=slug).first()
            if not event or event.state not in ("Published", "Ongoing"):
                raise UserError(t("This event is not open for registration."))

            # An event that sells tickets admits through a ticket and nothing else: leaving
            # the ticket out (or naming another event's) used to register a confirmed
            # attendee — badge, join link and all — for an event that was meant to be paid.
            # Only a FREE ticket that is on sale right now registers here; paid tiers go
            # through the shop.
            tickets = await get_model("EventTicket").filter(event=event.id).all()
            ticket = None
            if tickets or ticket_id:
                ticket = next((tk for tk in tickets if str(tk.id) == str(ticket_id)), None)
                if ticket is None:
                    raise UserError(t("Please choose a ticket."))
                if not ticket.is_free:
                    raise UserError(t("This ticket must be purchased."))
                if not ticket.is_on_sale():
                    raise UserError(t("This ticket is not on sale."))

            contact = await get_model("Contact").for_public_submission(
                name, email, phone, event.company_id)
            registration = await get_model("Registration").create([{
                "event": event.id,
                "ticket": ticket.id if ticket else None,
                "attendee": contact.id,
                "attendee_name": name,
                "attendee_email": email,
                "attendee_phone": phone,
                "state": "Confirmed" if event.auto_confirm else "Draft",
                "source": "Website",
            }])
        return JSONResponse({
            "ok": True,
            "state": registration.state,
            "token": registration.public_token,
            "badge_url": f"/events/badge/{registration.public_token}",
        })

    # --------------------------------------------------------------- badge
    @route("/events/badge/{token}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def event_badge(self, request: Request, token: str):
        page, rc, ctx = await self._events_shell(request, f"events/badge/{token}", "Badge")
        if rc is None:
            return page
        with elevate():
            registration = await get_model("Registration").filter(public_token=token).first()
            if not registration or registration.state == "Cancelled":
                return await self._events_render(request, "event_invalid.jinja", page, rc, ctx)
            badge = await self._badge_view(registration, ctx)
        return await self._events_render(request, "event_badge.jinja", page, rc, ctx, badge=badge)

    async def _badge_view(self, registration, ctx=None):
        """The web badge's template context — the on-screen twin of the printed badge."""
        await registration.fetch_related("event", "ticket")
        event = registration.event
        return {
            "attendee_name": registration.attendee_name or "",
            "event_name": event.name if event else "",
            # The day it happens where it happens (a 9:00 Sydney keynote is the 11th even while
            # it is still the 10th in UTC), written in the reader's locale.
            "event_date": (
                format_date(event.date_begin, reader_locale(ctx or {}), event.announce_zone())
                if event and event.date_begin else ""
            ),
            "location": (event.location if event else "") or "",
            "ticket": registration.ticket.name if registration.ticket else "",
            "token": registration.public_token,
            "state": registration.state,
            # The QR encodes the token itself — the exact string the on-site Scan Badges
            # box matches on — so an attendee holding up their phone is checked in with
            # no typing. A URL here would scan as a link and match nothing.
            "qr": qr_data_uri(registration.public_token),
        }
