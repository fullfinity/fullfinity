# SPDX-License-Identifier: Apache-2.0
"""Public booking surface — a Calendly-style flow on the website-independent web
shell (``__inherit__ = "web"``).

Anonymous visitors browse published services (``/book``), open one (``/book/<slug>``),
and the ``BookingWidget`` island walks them through staff → date → time → their
details. Every read/write runs under ``elevate()`` because the visitor has no
session; the server always re-derives the real open slots (never trusting a
client-sent time) and re-checks the public-booking toggle. Guests manage their
booking from a tokenised link (``/book/manage/<token>``) with no login.

Free services confirm immediately; services that need manual approval stay Draft;
paid services (with the ``appointments_ecommerce`` add-on) return a pay link and
stay Draft until payment confirms.
"""

import os
import re
from datetime import date, timedelta, timezone

from dateutil.parser import isoparse
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse
from jinja2 import Environment, FileSystemLoader

from fullfinity.engine.altcha import verify_solution
from fullfinity.engine.base import Q, as_company, company_today, elevate, get_model, t, UserError
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.locale_format import normalize_locale, reader_locale_tag
from fullfinity.modules.core.timezones import iana_zone, zone_name
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.utils import image_url
from fullfinity.engine.jinja_filters import (
    ambient_number_locale,
    install_translation_global,
)

_template_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "templates")
_env = install_translation_global(
    Environment(loader=FileSystemLoader(_template_dir), autoescape=True)
)

# Default availability window a /book/api/slots call returns, and the hard cap on a
# single request's span (a month grid spans up to ~6 weeks of cells).
_SLOT_PAGE_DAYS = 14
_MAX_SLOT_SPAN_DAYS = 42




def _to_naive_utc(dt):
    if dt is None:
        return None
    if isinstance(dt, str):
        dt = isoparse(dt)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


_HEX_COLOUR = re.compile(r"^#[0-9a-fA-F]{3,8}$")

class BookingController(Controller):
    __inherit__ = "web"

    # --------------------------------------------------------------- shell
    async def _book_shell(self, request: Request, path: str, name: str):
        self._current_request = request
        self._preview_mode = False
        self._draft_settings = None
        self._preview_theme_module_id = None
        db_result = await self._handle_database_selection(request, path)
        if db_result is not None:
            return db_result, None, None
        page = self._create_dynamic_page(name, meta_description=t("Book an appointment."))
        request_context = await self._get_request_context(request, path)
        render_context = await self._build_render_context(page, [], request_context)
        return page, request_context, render_context

    async def _book_render(self, request, template_name, page, request_context, render_context, **extra):
        render_context.update(extra)
        # Templates translate explicitly via the {{ t('…') }} global (from render_context)
        # — only the wrapped literals translate, never dynamic values. No blind
        # auto_translate substring pass, which can corrupt dynamic data.
        content = _env.get_template(template_name).render(**render_context)
        html = await self._render_page(page, [content], render_context)
        return await self._build_response(request, html, request_context)

    # --------------------------------------------------------------- helpers
    async def _public_booking_open(self):
        allow = await get_model("Configuration").get_config("appointments_allow_public_booking")
        return allow is not False

    async def _published_type(self, slug):
        return await get_model("AppointmentType").filter(slug=slug, published=True, active=True).first()

    async def _service_config(self, appt_type):
        """Props for the BookingWidget island + template context."""
        await appt_type.fetch_related("staff")
        # The price label is built here rather than in the template, so it has to resolve the
        # visitor's language itself to group the figure their way.
        number_format = await ambient_number_locale()
        staff = [
            {"id": u.id, "name": u.name}
            for u in sorted(appt_type.staff or [], key=lambda u: u.name or "")
            if u.active
        ]
        return {
            "slug": appt_type.slug,
            "name": appt_type.name,
            "description": appt_type.description or "",
            "duration": appt_type.duration,
            "location_type": appt_type.location_type,
            "timezone": zone_name(appt_type.timezone),
            "assignment": appt_type.assignment,
            "price": appt_type.price,
            "price_label": format_monetary(appt_type.price, appt_type.currency, locale=number_format),
            "staff": staff,
            "slots_url": "/book/api/slots",
            "reserve_url": "/book/api/reserve",
            # The page's own formatting locale, sent back with every slot request: the API
            # call has no page render behind it, so it would otherwise not know the reader.
            "locale": reader_locale_tag(),
        }

    # --------------------------------------------------------------- listing
    @route("/book", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def book_list(self, request: Request):
        page, rc, ctx = await self._book_shell(request, "book", "Book an Appointment")
        if rc is None:
            return page
        number_format = await ambient_number_locale()
        with elevate():
            types = await get_model("AppointmentType").filter(
                published=True, active=True,
            ).order_by("sequence ASC", "name ASC").all()
            cards = [{
                "name": t.name,
                "slug": t.slug,
                "description": t.description or "",
                "duration": t.duration,
                "location_type": t.location_type,
                "price": t.price,
                "price_label": format_monetary(t.price, t.currency, locale=number_format),
                "url": f"/book/{t.slug}",
                "image_url": image_url(t.image, 512) or None,
                # The service's colour as the card's accent — only a real hex colour reaches
                # the style attribute.
                "color": t.color if t.color and _HEX_COLOUR.match(t.color) else None,
            } for t in types]
        return await self._book_render(request, "book_list.jinja", page, rc, ctx, services=cards)

    # --------------------------------------------------------------- service page
    @route("/book/{slug}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def book_page(self, request: Request, slug: str):
        page, rc, ctx = await self._book_shell(request, f"book/{slug}", "Book an Appointment")
        if rc is None:
            return page
        with elevate():
            appt_type = await self._published_type(slug)
            if not appt_type:
                return await self._book_render(request, "book_invalid.jinja", page, rc, ctx)
            config = await self._service_config(appt_type)
            config["allow_public"] = await self._public_booking_open()
        return await self._book_render(
            request, "book_page.jinja", page, rc, ctx, service=config, book_config=config,
        )

    # --------------------------------------------------------------- slots API
    @route("/book/api/slots", methods=["POST"], auth="public")
    async def book_slots(self, request: Request):
        body = await request.json()
        slug = (body.get("slug") or "").strip()
        staff_id = body.get("staff_id")
        with elevate():
            appt_type = await self._published_type(slug)
            if not appt_type:
                raise UserError("This service is not available.")

            today = await company_today(appt_type.company_id)  # the business's day, not the server's
            day_from = self._parse_day(body.get("date_from"), today)
            if day_from < today:
                day_from = today
            day_to = self._parse_day(body.get("date_to"), day_from + timedelta(days=_SLOT_PAGE_DAYS - 1))
            # Cap a single request's span (a month grid is ~6 weeks) so it can't scan
            # an unbounded range, and never past the service's booking window.
            if day_to > day_from + timedelta(days=_MAX_SLOT_SPAN_DAYS - 1):
                day_to = day_from + timedelta(days=_MAX_SLOT_SPAN_DAYS - 1)
            max_day = today + timedelta(days=max(1, appt_type.max_advance_days or 60))
            if day_to > max_day:
                day_to = max_day
            if day_to < day_from:
                day_to = day_from

            # Customer picks staff only when the service is customer-chosen.
            staff = None
            expose_staff = appt_type.assignment == "Chosen by Customer"
            if expose_staff and staff_id:
                staff = await get_model("User").filter(id=staff_id).first()

            # The customer's calendar days are in THEIR zone, so a day at either edge can
            # draw on the service's neighbouring day — fetch one day of padding each side
            # (still inside the booking window) and let the grouping keep what falls in range.
            visitor_zone = iana_zone(body.get("timezone"))
            fetch_from = max(today, day_from - timedelta(days=1)) if visitor_zone else day_from
            fetch_to = min(max_day, day_to + timedelta(days=1)) if visitor_zone else day_to
            slots = await appt_type.get_available_slots(fetch_from, fetch_to, staff=staff)
            days = appt_type.group_slots(
                slots, expose_staff and staff is not None, visitor_zone,
                day_from=day_from, day_to=day_to,
                locale_tag=normalize_locale(body.get("locale")) or reader_locale_tag(),
            )
        return JSONResponse({"timezone": visitor_zone or zone_name(appt_type.timezone), "days": days})

    def _parse_day(self, value, default):
        if not value:
            return default
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return default

    # --------------------------------------------------------------- reserve
    @route("/book/api/reserve", methods=["POST"], auth="public")
    async def book_reserve(self, request: Request):
        body = await request.json()
        slug = (body.get("slug") or "").strip()
        start = (body.get("start") or "").strip()
        name = (body.get("name") or "").strip()
        email = (body.get("email") or "").strip()
        phone = (body.get("phone") or "").strip()
        message = (body.get("message") or "").strip()
        staff_id = body.get("staff_id")
        if not name or not email:
            raise UserError("Please enter your name and email.")
        if not start:
            raise UserError("Please choose a time.")
        # Every reservation holds a staff member's time and writes a contact, so a script
        # must not be able to fire them off for free: the same single-use proof of work
        # the signup and contact forms require.
        if not verify_solution(body.get("altcha") or ""):
            raise UserError(t("Human verification failed. Please try again."))

        with elevate():
            if not await self._public_booking_open():
                raise UserError("Online booking is currently closed.")
            appt_type = await self._published_type(slug)
            if not appt_type:
                raise UserError("This service is not available.")

            start_utc = _to_naive_utc(start)
            staff = None
            if appt_type.assignment == "Chosen by Customer" and staff_id:
                staff = await get_model("User").filter(id=staff_id).first()

            # Authoritative server-side re-check — the client can never invent a slot.
            member, end = await appt_type.resolve_booking_slot(start_utc, staff=staff)
            if not member:
                raise UserError("Sorry, that time was just taken. Please choose another.")

            contact = await get_model("Contact").for_public_submission(
                name, email, phone, appt_type.company_id)
            appointment = (await get_model("Appointment").create([{
                "appointment_type": appt_type.id,
                "staff": member.id,
                "customer": contact.id,
                "customer_name": name,
                "customer_email": email,
                "customer_phone": phone,
                "customer_timezone": iana_zone(body.get("timezone")),
                "message": message,
                "start_time": start_utc,
                "end_time": end,
                "state": "Draft",
                "source": "Website",
                "company": appt_type.company_id,
            }]))[0]
            result = await appointment.finalize_booking()
        return JSONResponse(result)

    # --------------------------------------------------------------- manage
    @route("/book/manage/{token}", methods=["GET"], auth="public", response_class=HTMLResponse)
    async def book_manage(self, request: Request, token: str):
        page, rc, ctx = await self._book_shell(request, f"book/manage/{token}", "Manage Booking")
        if rc is None:
            return page
        with elevate():
            appt = await get_model("Appointment").filter(public_token=token).first()
            if not appt:
                return await self._book_render(request, "book_invalid.jinja", page, rc, ctx)
            await appt.fetch_related("appointment_type", "staff")
            appt_type = appt.appointment_type
            can_change = await appt.guest_may_change()
            view = {
                "token": token,
                "slug": appt_type.slug if appt_type else "",
                "service": appt_type.name if appt_type else "Appointment",
                "when": appt._local_display(),
                "timezone": appt.customer_timezone or zone_name(appt_type.timezone),
                "staff": appt.staff.name if appt.staff else "",
                "location": appt.location or "",
                "location_type": appt_type.location_type if appt_type else "",
                "state": appt.state,
                "can_change": can_change,
                "assignment": appt_type.assignment if appt_type else "",
                "slots_url": "/book/api/slots",
                "reschedule_url": f"/book/api/manage/{token}/reschedule",
                "cancel_url": f"/book/api/manage/{token}/cancel",
            }
        return await self._book_render(request, "book_manage.jinja", page, rc, ctx, booking=view, manage_config=view)

    @route("/book/api/manage/{token}/cancel", methods=["POST"], auth="public")
    async def book_manage_cancel(self, request: Request, token: str):
        with elevate():
            appt = await get_model("Appointment").filter(public_token=token).first()
            if not appt:
                raise UserError("Booking not found.")
            if appt.state == "Cancelled":
                return JSONResponse({"ok": True, "state": "Cancelled"})
            # Enforced here, not just hidden on the page: a delivered, missed or imminent
            # booking must not be cancelled (and, when paid, refunded) by a crafted POST.
            if not await appt.guest_may_change():
                raise UserError(t("This booking can no longer be changed online. Please contact us."))
            await appt.action_cancel(reason="Cancelled by guest")
        return JSONResponse({"ok": True, "state": "Cancelled"})

    @route("/book/api/manage/{token}/reschedule", methods=["POST"], auth="public")
    async def book_manage_reschedule(self, request: Request, token: str):
        body = await request.json()
        start = (body.get("start") or "").strip()
        if not start:
            raise UserError("Please choose a new time.")
        with elevate():
            appt = await get_model("Appointment").filter(public_token=token).first()
            if not appt:
                raise UserError("Booking not found.")
            if not await appt.guest_may_change():
                raise UserError(t("This booking can no longer be changed online. Please contact us."))
            await appt.action_reschedule(_to_naive_utc(start))
            visitor_zone = iana_zone(body.get("timezone"))
            if visitor_zone and visitor_zone != appt.customer_timezone:
                await appt.update(customer_timezone=visitor_zone)
            await appt.fetch_related("appointment_type")
            when = appt._local_display()
        return JSONResponse({"ok": True, "when": when})
