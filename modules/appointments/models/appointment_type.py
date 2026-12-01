# SPDX-License-Identifier: Apache-2.0
"""Appointment Type — a bookable service (like a Calendly event type).

An appointment type defines *what* can be booked (duration, buffers, how far
ahead, which staff deliver it, where it happens) and knows how to compute the
real open slots for a given date range. Availability is derived from each staff
member's Work Schedule (their weekly hours + holidays) — or the type-level
schedule instead, when one is set — minus their existing appointments and their live
calendar (local meetings, and Google Calendar once that integration is on).

This is the single source of truth for "what times are actually bookable" — the
public page, the backend booking, and the server-side re-validation on reserve
all call ``get_available_slots`` / ``resolve_booking_slot`` so a client can never
conjure a slot that isn't genuinely free.
"""

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import date, datetime, timedelta, timezone
import re
import pytz
from fullfinity.modules.core.timezones import TIMEZONE_CHOICES, iana_zone, zone_name


ASSIGNMENT_METHODS = ["Chosen by Customer", "Automatically Assigned"]
LOCATION_TYPES = ["In Person", "Phone Call", "Video Call"]


def _slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug or "service"


class AppointmentType(Model):
    _verbose_name = "Appointment Type"
    _name_field = "name"
    _track = True
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(
        max_length=200, required=True, index=True, description="Name",
        hint="What the customer books — e.g. 'Initial Consultation', 'Haircut', 'Product Demo'.",
    )
    # Made from the name unless somebody gives one (compute_slug); kept unique.
    slug = Char(
        max_length=200, required=True, unique=True, description="URL Slug",
        hint="Public booking address: /book/<slug>. Auto-filled from the name.",
        calculate="compute_slug", store=True, readonly=False,
    )
    active = Boolean(default=True, description="Active")
    published = Boolean(
        default=True, description="Published",
        hint="Show this service on the public booking page. Unpublish to keep it backend-only.",
    )
    sequence = Integer(default=10, description="Sequence")
    color = Char(max_length=20, default="#2563EB", description="Colour",
                  hint="Its appointments are drawn in this colour on the calendar and the staff board, "
                  "and its card on the booking page carries it.")

    description = Text(description="Description", hint="Shown to the customer on the booking page.")
    image = File(description="Image", public=True)
    confirmation_message = Text(
        description="Confirmation Message",
        hint="Extra note shown to the customer once their booking is confirmed (optional).",
    )

    # === Duration & scheduling rules ===
    duration = Integer(
        default=30, required=True, description="Duration (minutes)",
        hint="How long the appointment lasts.",
    )
    slot_interval = Integer(
        default=30, description="Start-Time Interval (minutes)",
        hint="Granularity of offered start times, e.g. 30 = slots at :00 and :30.",
    )
    buffer_before = Integer(
        default=0, description="Buffer Before (minutes)",
        hint="Free gap kept before each appointment.",
    )
    buffer_after = Integer(
        default=0, description="Buffer After (minutes)",
        hint="Free gap kept after each appointment.",
    )
    min_notice_hours = Integer(
        default=2, description="Minimum Notice (hours)",
        hint="Customers can't book a slot starting sooner than this many hours from now, "
        "nor cancel or reschedule online once their appointment is closer than this.",
    )
    max_advance_days = Integer(
        default=60, description="Booking Window (days)",
        hint="How far into the future customers may book.",
    )

    # === Who / where ===
    assignment = Selection(
        choices=ASSIGNMENT_METHODS, default="Chosen by Customer", description="Staff Assignment",
        hint="Whether the customer picks a staff member, or one is auto-assigned from those free.",
    )
    staff = ManyToMany(
        "User", through="FkAppointmentTypeStaff", related_name="appointment_types",
        description="Staff", hint="Team members who deliver this service. Their working hours drive availability.",
        clone=False,
        filter="Q(groups__identifier='core_internal')",
    )
    schedule = ManyToOne(
        "WorkSchedule", related_name="appointment_types", on_delete="SET NULL",
        description="Availability Schedule",
        # Replaces each staff member's own hours for this service (pinned by
        # test_a_type_level_schedule_narrows_the_staff_hours); their bookings, meetings and
        # time off still block it.
        hint="Optional. Offer this service only in these hours, instead of each staff member's own "
        "working hours. Leave empty to use each staff member's working hours.",
    )
    timezone = Selection(
        choices=TIMEZONE_CHOICES, default="UTC", description="Timezone",
        hint="Timezone the availability hours are expressed in, and shown to customers.",
    )
    location_type = Selection(
        choices=LOCATION_TYPES, default="Video Call", description="Location Type",
    )
    location = Char(
        max_length=500, description="Location / Instructions",
        hint="Address for in-person, dial-in details for phone. Video calls get an auto-generated link.",
    )

    requires_confirmation = Boolean(
        default=False, description="Manual Confirmation",
        hint="Hold new bookings as Draft until a staff member confirms, instead of confirming automatically.",
    )
    price = Monetary(
        default=0.0, description="Price",
        hint="Reference price. Charging requires the Appointments — Sell Online add-on; 0 = free to book.",
        currency_field="currency",
    )
    # Currency the price is quoted in — the owning company's.
    currency = ManyToOne(
        "Currency",
        related_name="appointment_types_currency",
        description="Currency",
        related_field="company__currency",
        store=False,
        on_delete="SET NULL",
    )

    company = ManyToOne(
        "Company", related_name="appointment_types", required=True,
        on_delete="CASCADE", default=lambda self: get_user_company(self),
    )
    appointments = OneToMany("Appointment", "appointment_type", description="Appointments")

    # === Computed ===
    appointment_count = Integer(
        default=0, description="Appointments", aggregate=Count("appointments"), store=False,
    )
    public_url = Char(url=True,
        max_length=255, description="Booking Link", calculate="_compute_public_url", store=False,
    )

    @Model.calculate()
    async def _compute_public_url(self):
        # Absolute: this is the link a user copies out of the form and sends to a customer,
        # so it has to survive leaving the app.
        base = await get_base_url()
        for record in self:
            record.public_url = f"{base}/book/{record.slug}" if record.slug else ""

    async def create(cls, records):
        """A slug the caller gives is still made URL-safe and unique; one left out is made
        from the name by `compute_slug`."""
        given = [record for record in records if record.get("slug")]
        if given:
            unique = await cls._unique_slugs([_slugify(record["slug"]) for record in given])
            for record, slug in zip(given, unique):
                record["slug"] = slug
        return await super().create(records)

    @Model.calculate("name")
    async def compute_slug(self):
        """The name as a booking address, for a service created without one — through the
        API or an import as much as on the form. A slug somebody set stands when the name
        changes: links already sent to customers keep working."""
        types = list(self)
        if not types:
            return
        needing = [record for record in types if not record.slug and record.name]
        derived = {}
        if needing:
            slugs = await self._unique_slugs(
                [_slugify(record.name) for record in needing],
                exclude_ids=[record.id for record in needing if record.id],
            )
            derived = {id(record): slug for record, slug in zip(needing, slugs)}
        for record in types:
            record.slug = derived.get(id(record), record.slug)

    async def _unique_slug(cls, base, exclude_id=None):
        """Return `base`, or `base-2`, `base-3`… so slugs stay unique."""
        return (await cls._unique_slugs([base], exclude_ids=[exclude_id] if exclude_id else []))[0]

    async def _unique_slugs(cls, bases, exclude_ids=()):
        """One unique slug per base, in order — `base`, else `base-2`, `base-3`… — read in
        ONE query for the whole list, and distinct from each other as well as from the
        slugs already taken (by any record but `exclude_ids`)."""
        if not bases:
            return []
        q = Q(slug__in=sorted(set(bases)))
        for base in set(bases):
            q = q | Q(slug__startswith=f"{base}-")
        if exclude_ids:
            q = q & ~Q(id__in=list(exclude_ids))
        taken = {row.slug for row in await cls.filter(q).include_archived().all()}
        result = []
        for base in bases:
            candidate, n = base, 1
            while candidate in taken:
                n += 1
                candidate = f"{base}-{n}"
            taken.add(candidate)
            result.append(candidate)
        return result

    @Model.validate("duration", "slot_interval", "max_advance_days")
    def _validate_numbers(self):
        if (self.duration) <= 0:
            raise ValidationError("Duration must be greater than zero.")
        if (self.slot_interval) <= 0:
            raise ValidationError("Start-time interval must be greater than zero.")
        if (self.max_advance_days) <= 0:
            raise ValidationError("Booking window must be at least one day.")

    async def action_view_appointments(self):
        return await get_action(
            model="Appointment",
            global_filter=f"Q(appointment_type__eq={self.id})",
        )

    # ------------------------------------------------------------------ tz
    def _tz(self):
        try:
            return pytz.timezone(zone_name(self.timezone))
        except Exception:
            return pytz.UTC

    def display_zone(self, visitor_zone=None):
        """The zone times are shown to a customer in: the zone they chose on the booking
        page when it is a real IANA zone, else the service's own."""
        name = iana_zone(visitor_zone)
        if name:
            return pytz.timezone(name)
        return self._tz()

    def group_slots(self, slots, expose_staff, visitor_zone=None, day_from=None, day_to=None, locale_tag=None):
        """Group raw slots ({start, end, staff}, UTC) into days for the booking page, in the
        customer's zone (see `display_zone`). A slot that is 23:30 for the service is
        tomorrow morning for a customer eight hours east, so the DAY is decided in their zone
        too — never in the service's. `day_from`/`day_to` (the customer's calendar range)
        drop days that fell outside it once shifted. ``expose_staff`` False (auto-assign)
        dedupes to distinct times. Day and time labels are written in `locale_tag` (the
        booking page's formatting locale) — "Tue, Nov 10 · 2:00 PM" for an American,
        "Tue, 10 Nov · 14:00" for a Briton."""
        from fullfinity.engine.locale_format import format_day, format_time, reader_locale_tag

        locale_tag = locale_tag or reader_locale_tag()
        tz = self.display_zone(visitor_zone)
        by_day = {}
        seen_times = set()
        for s in slots:
            start_utc = s["start"]
            local = self._utc_to_local(start_utc, tz)
            day = local.date()
            if (day_from and day < day_from) or (day_to and day > day_to):
                continue
            day_key = day.isoformat()
            if not expose_staff:
                if start_utc in seen_times:
                    continue
                seen_times.add(start_utc)
            entry = {
                "start": start_utc.replace(tzinfo=timezone.utc).isoformat(),
                # `local` is already the customer's wall-clock time, so no further shift.
                "label": format_time(local.replace(tzinfo=None), locale_tag),
            }
            if expose_staff:
                entry["staff_id"] = s["staff"].id
                entry["staff_name"] = s["staff"].name
            by_day.setdefault(day_key, {"date": day_key, "label": format_day(local.replace(tzinfo=None), locale_tag), "slots": []})
            by_day[day_key]["slots"].append(entry)
        return [by_day[k] for k in sorted(by_day.keys())]

    def _local_to_utc(self, naive_local, tz):
        """A naive datetime in the type's timezone → naive UTC (how times are stored)."""
        return tz.localize(naive_local).astimezone(pytz.UTC).replace(tzinfo=None)

    def _utc_to_local(self, naive_utc, tz):
        return pytz.UTC.localize(naive_utc).astimezone(tz).replace(tzinfo=None)

    @staticmethod
    def _as_naive_utc(dt):
        if dt is None:
            return None
        if isinstance(dt, str):
            from dateutil.parser import isoparse
            dt = isoparse(dt)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt

    # ------------------------------------------------------------- staff set
    async def get_staff(self):
        """Active staff who deliver this service (those with a usable schedule are
        filtered per-member during slot generation)."""
        await self.fetch_related("staff")
        return [u for u in (self.staff or []) if u.active]

    # -------------------------------------------------------- slot generation
    async def get_available_slots(self, day_from, day_to, staff=None):
        """Open slots across ``[day_from, day_to]`` (inclusive local dates).

        Returns a list of ``{"start": naive_utc, "end": naive_utc, "staff": User}``
        tuples-as-dicts, one per (staff, start). The caller groups/dedupes for
        display. ``staff`` restricts to a single member (customer-chosen flow).
        """
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        notice_cutoff = now_utc + timedelta(hours=max(0, self.min_notice_hours))
        max_cutoff = now_utc + timedelta(days=max(1, self.max_advance_days or 60))
        duration = timedelta(minutes=self.duration or 30)
        step = timedelta(minutes=self.slot_interval or self.duration or 30)
        buf_before = timedelta(minutes=self.buffer_before)
        buf_after = timedelta(minutes=self.buffer_after)
        tz = self._tz()

        await self.fetch_related("schedule")
        type_schedule = self.schedule

        # `staff` narrows the service's own staff to one member — it never adds anyone. The
        # booking page passes an id the visitor sent; taking it at its word let any user
        # (another company's staff, a portal user, the admin) be listed and booked.
        members = await self.get_staff()
        if staff is not None:
            members = [m for m in members if m.id == staff.id]

        results = []
        for member in members:
            results.extend(
                await self._staff_slots(
                    member, day_from, day_to, tz, type_schedule,
                    duration, step, buf_before, buf_after, notice_cutoff, max_cutoff,
                )
            )
        results.sort(key=lambda r: (r["start"], r["staff"].id))
        return results

    async def _staff_slots(
        self, member, day_from, day_to, tz, type_schedule,
        duration, step, buf_before, buf_after, notice_cutoff, max_cutoff,
    ):
        await member.fetch_related("work_schedule", "default_company")
        schedule = type_schedule or member.work_schedule
        if not schedule:
            return []
        await schedule.fetch_related("lines")
        lines = schedule.lines or []
        for line in lines:
            await line.fetch_related("shift")
            line._shift_obj = line.shift
        holidays = await schedule.get_applicable_holidays(company=member.default_company)

        # Busy window in UTC (pad a day each side so tz offsets never clip an edge).
        win_start = self._local_to_utc(datetime.combine(day_from - timedelta(days=1), datetime.min.time()), tz)
        win_end = self._local_to_utc(datetime.combine(day_to + timedelta(days=2), datetime.min.time()), tz)

        Appointment = get_model("Appointment")
        appts = await Appointment.filter(
            Q(staff=member.id) & ~Q(state="Cancelled")
            & Q(start_time__lt=win_end) & Q(end_time__gt=win_start)
        ).all()
        busy = [(self._as_naive_utc(a.start_time), self._as_naive_utc(a.end_time)) for a in appts]
        busy += await get_model("Meeting").get_busy_intervals(member, win_start, win_end)

        # Dates the staff member is fully off (e.g. approved HR leave). Empty unless a
        # module (hr) supplies per-user unavailability. Each band is full-day; collect
        # the local dates it covers so those days yield no slots.
        off_dates = set()
        for band in await get_model("User").unavailable_intervals(member, win_start, win_end):
            bs, be = band[0], band[1]
            if bs is None or be is None:
                continue
            cur = bs.date() if hasattr(bs, "date") else date.fromisoformat(str(bs)[:10])
            endd = be.date() if hasattr(be, "date") else date.fromisoformat(str(be)[:10])
            while cur < endd:
                off_dates.add(cur)
                cur += timedelta(days=1)

        def fits(s):
            foot_start = s - buf_before
            foot_end = s + duration + buf_after
            for (bs, be) in busy:
                if bs is None or be is None:
                    continue
                if foot_start < be and bs < foot_end:
                    return False
            return True

        out = []
        d = day_from
        while d <= day_to:
            if d in off_dates:
                d += timedelta(days=1)
                continue
            intervals = schedule.get_available_intervals_on_date(lines, d, holidays=holidays)
            for (istart_local, iend_local, _shift, _cap) in intervals:
                istart = self._local_to_utc(istart_local, tz)
                iend = self._local_to_utc(iend_local, tz)
                s = istart
                while s + duration <= iend:
                    if notice_cutoff <= s <= max_cutoff and fits(s):
                        out.append({"start": s, "end": s + duration, "staff": member})
                    s += step
            d += timedelta(days=1)
        return out

    async def resolve_booking_slot(self, start_utc, staff=None):
        """Authoritative server-side check: is ``start_utc`` really an offered slot?

        Recomputes availability for that day and returns ``(staff_member, end_utc)``
        if the slot is genuinely open (picking a free member when auto-assigning),
        else ``(None, None)``. Never trust a client-supplied slot without this.
        """
        start_utc = self._as_naive_utc(start_utc)
        tz = self._tz()
        local_day = self._utc_to_local(start_utc, tz).date()
        candidates = await self.get_available_slots(local_day, local_day, staff=staff)
        matches = [c for c in candidates if c["start"] == start_utc]
        if not matches:
            return None, None
        if staff is not None:
            for c in matches:
                if c["staff"].id == staff.id:
                    return c["staff"], c["end"]
            return None, None
        # Auto-assign: fewest existing (non-cancelled) appointments wins for load-balancing.
        Appointment = get_model("Appointment")
        best = None
        best_load = None
        for c in matches:
            load = await Appointment.filter(Q(staff=c["staff"].id) & ~Q(state="Cancelled")).count()
            if best_load is None or load < best_load:
                best, best_load = c, load
        return (best["staff"], best["end"]) if best else (None, None)


class FkAppointmentTypeStaff(Model):
    appointment_type = ManyToOne("AppointmentType", related_name="type_staff_links", on_delete="CASCADE")
    user = ManyToOne("User", related_name="staff_type_links", on_delete="CASCADE")
