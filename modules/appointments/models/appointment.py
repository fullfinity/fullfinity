# SPDX-License-Identifier: Apache-2.0
"""Appointment — a single booking of an Appointment Type with a staff member.

Lifecycle: Draft (slot is held) → Confirmed (a Meeting is created, which carries
the calendar entry, video link and reminders, and syncs to the staff member's
Google Calendar when that integration is installed) → Completed / No Show, or
Cancelled (slot released, meeting removed).

Every path that books a slot funnels through ``_reserve_slot`` — a row-locking
double-booking guard modelled on the events seat guard — so two customers can
never both grab the same staff member's time. Payment is deliberately NOT part of
this module: ``requires_payment`` / ``reservation_result`` / ``_pre_cancel`` are
seams the ``appointments_ecommerce`` add-on overrides to charge and refund.
"""

import secrets
from datetime import datetime, timedelta, timezone

from fullfinity.engine.base import *
from dateutil.parser import isoparse
from html import escape as html_escape

from fullfinity.modules.core.ics import build_ics


APPOINTMENT_STATES = ["Draft", "Confirmed", "Completed", "No Show", "Cancelled"]
# States that hold the staff member's time (block the slot for anyone else).
SLOT_HOLDING_STATES = ["Draft", "Confirmed", "Completed", "No Show"]
APPOINTMENT_SOURCES = ["Website", "Backend", "Phone", "Purchased"]


def _fk_id(value):
    """Normalize an id-or-record to an id."""
    if value is None:
        return None
    return value.id if hasattr(value, "id") else value


def _now_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Appointment(Model):
    _verbose_name = "Appointment"
    _name_field = "name"
    _track = True
    _order_by = ["start_time DESC"]
    _collaborate = True
    _follow_fields = ["staff", "customer"]
    # Delivered, missed or cancelled, the appointment is a record of what happened (and, when
    # paid, what the order was for): its time, staff member and guest no longer move. A
    # cancelled booking is confirmed again before it changes. The confirmation/cancellation
    # stamps stay writable because re-confirming clears them in the same write that leaves
    # Cancelled (judged against Cancelled). Cancelling unlinks the deleted meeting elevated,
    # as the system step it is.
    _controlled_edits = [{
        "id": "closed",
        "condition": "Q(state__in=['Completed', 'No Show', 'Cancelled'])",
        "exclusions": ["state", "confirmed_on", "cancelled_on", "cancel_reason"],
        "message": "This appointment is over or cancelled. Confirm it again to change it.",
    }]

    name = Char(
        max_length=255, description="Reference", calculate="_compute_name", store=True, index=True,
    )
    appointment_type = ManyToOne(
        # RESTRICT: deleting a service must not silently delete the bookings made for it.
        "AppointmentType", related_name="appointments", required=True, on_delete="RESTRICT",
        description="Service",
    )
    # The service's colour, read by the calendar and the staff board (`display_mode: color`)
    # so each kind of booking is told apart at a glance.
    type_color = Char(
        max_length=20, related_field="appointment_type__color", store=False, description="Service Colour",
    )
    staff = ManyToOne(
        "User", related_name="appointments", on_delete="SET NULL", description="Staff",
        filter="Q(groups__identifier='core_internal')",
    )
    customer = ManyToOne(
        "Contact", related_name="appointments", required=True, on_delete="CASCADE", description="Customer",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )
    customer_name = Char(max_length=255, description="Name", searchable=True)
    customer_email = Char(max_length=255, description="Email", searchable=True)
    customer_phone = Char(max_length=64, phone=True, description="Phone")
    # The IANA zone the customer booked in (their browser's, or the one they picked on the
    # booking page) — so the confirmation, the manage page and the reminder tell them the
    # time the way they read it, not the way the business does. Blank for a backend booking.
    customer_timezone = Char(
        max_length=64, description="Customer Timezone",
        hint="The zone the customer booked in; their confirmation shows the time in it.",
    )
    message = Text(description="Message", hint="Anything the customer wants you to know before the appointment.")

    start_time = Datetime(required=True, description="Start")
    end_time = Datetime(required=True, description="End")

    state = Selection(
        choices=APPOINTMENT_STATES, default="Draft", description="Status",
        hint="Draft holds the slot; Confirmed creates the calendar meeting.",
    )
    source = Selection(choices=APPOINTMENT_SOURCES, default="Backend", description="Source")

    location = Char(max_length=500, description="Location", hint="Resolved address or video link for this appointment.")
    meeting = ManyToOne(
        "Meeting", related_name="appointment", on_delete="SET NULL", description="Calendar Meeting",
    )

    public_token = Char(
        max_length=64, index=True, clone=False, description="Manage Token",
        hint="Lets the guest reschedule/cancel from a link without logging in.",
    )
    confirmed_on = Datetime(description="Confirmed On")
    cancelled_on = Datetime(description="Cancelled On")
    cancel_reason = Text(description="Cancellation Reason")

    company = ManyToOne(
        "Company", related_name="appointments", required=True, on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )

    @Model.calculate("customer_name", "appointment_type", "start_time")
    async def _compute_name(self):
        for record in self:
            type_name = ""
            if record.appointment_type_id:
                type_name = record.appointment_type.name if record.appointment_type else ""
            who = record.customer_name or "Guest"
            record.name = f"{who} · {type_name}" if type_name else who

    # ------------------------------------------------------------------ create
    async def create(cls, records):
        Contact = get_model("Contact")
        for record in records:
            if not record.get("public_token"):
                record["public_token"] = secrets.token_urlsafe(24)
            # Snapshot the customer's contact details for a stable historical record.
            customer_id = _fk_id(record.get("customer"))
            if customer_id and not record.get("customer_name"):
                contact = await Contact.filter(id=customer_id).first()
                if contact:
                    record.setdefault("customer_name", contact.name)
                    record.setdefault("customer_email", contact.email)
                    record.setdefault("customer_phone", contact.phone)
            state = record.get("state") or "Draft"
            if state in SLOT_HOLDING_STATES:
                await cls._reserve_slot(
                    _fk_id(record.get("staff")), record.get("start_time"), record.get("end_time"),
                )
        return await super().create(records)

    async def update(cls, records, **vals):
        # A backend edit that moves an appointment's time or staff must re-check the
        # double-booking guard, exactly like create does. Only relevant when the
        # scheduling fields change and the record still holds its slot.
        if any(k in vals for k in ("staff", "start_time", "end_time", "state")):
            for record in records:
                staff_id = _fk_id(vals["staff"]) if "staff" in vals else record.staff_id
                start = vals.get("start_time", record.start_time)
                end = vals.get("end_time", record.end_time)
                state = vals.get("state", record.state)
                if state in SLOT_HOLDING_STATES:
                    await cls._reserve_slot(staff_id, start, end, exclude_id=record.id)
        moved = cls._moved_confirmed(records, vals)
        result = await super().update(records, **vals)
        await cls._move_meetings(records, vals)
        # Whoever moved it — the customer from their link, staff on the form, the calendar or
        # the staff board — the customer is told the new time, once, from here. A move made in
        # the back office used to leave them turning up at the old time.
        for record in moved:
            await record._send_rescheduled()
        return result

    def _moved_confirmed(cls, records, vals):
        """The confirmed appointments whose start or end this write actually changes. A
        draft has told the customer nothing yet (its confirmation will carry the time), and a
        save that sends the same time back is not a move."""
        if "start_time" not in vals and "end_time" not in vals:
            return []
        moved = []
        for record in records:
            if vals.get("state", record.state) != "Confirmed":
                continue
            before = {"start_time": record.start_time, "end_time": record.end_time}
            if any(
                key in vals and cls._as_naive_utc(vals[key]) != cls._as_naive_utc(before[key])
                for key in before
            ):
                moved.append(record)
        return moved

    async def _move_meetings(cls, records, vals):
        """Keep each appointment's calendar meeting on its time and with its staff member.

        Every way an appointment moves — the form, the calendar, the staff board, a guest's
        reschedule — writes these fields, so the meeting follows here, once. It used to be
        moved only by the guest's reschedule: an appointment dragged on the calendar left
        its meeting (and the staff member's synced calendar) at the old time.
        """
        moved = {key: vals[key] for key in ("start_time", "end_time") if key in vals}
        if "staff" in vals:
            moved["organizer"] = _fk_id(vals["staff"])
        meeting_ids = [record.meeting_id for record in records if record.meeting_id]
        if not moved or not meeting_ids:
            return
        # Elevated for the reason _ensure_meeting is: the meeting is the staff member's,
        # moved by whoever moved the appointment.
        with elevate():
            await get_model("Meeting").filter(id__in=meeting_ids).update(**moved)

    async def _reserve_slot(cls, staff_id, start, end, exclude_id=None):
        """Row-locking guard against double-booking. Locks the staff member's row
        (SELECT … FOR UPDATE) so concurrent reservations for the same staff
        serialize, then re-checks for any overlapping non-cancelled appointment
        from the database before letting the caller create/move into the slot."""
        if not staff_id or not start or not end:
            return
        start = cls._as_naive_utc(start)
        end = cls._as_naive_utc(end)
        locked = await get_model("User").filter(id=staff_id).select_for_update().first()
        if locked is None:
            raise MissingError("Staff member not found.")
        q = (
            Q(staff=staff_id) & ~Q(state="Cancelled")
            & Q(start_time__lt=end) & Q(end_time__gt=start)
        )
        if exclude_id:
            q = q & ~Q(id=exclude_id)
        if await cls.filter(q).count() > 0:
            raise UserError("That time slot was just taken. Please choose another.")

    @staticmethod
    def _as_naive_utc(dt):
        if dt is None:
            return None
        if isinstance(dt, str):
            dt = isoparse(dt)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt

    # ------------------------------------------------------- booking finalization
    async def finalize_booking(self):
        """Decide what happens right after a slot is reserved, and return the JSON
        payload the booking page needs. Paid types (add-on) return a pay link and
        stay Draft; manual-confirmation types stay Draft; everything else confirms
        immediately."""
        await self.fetch_related("appointment_type")
        if await self.requires_payment():
            # The add-on's reservation_result creates the order and returns a pay link.
            return await self.reservation_result()
        appt_type = self.appointment_type
        if not (appt_type and appt_type.requires_confirmation):
            await self.action_confirm()
        return await self.reservation_result()

    async def requires_payment(self):
        """Seam: does booking this require payment first? Always False in the base
        app — the ``appointments_ecommerce`` add-on overrides it (price > 0)."""
        return False

    async def reservation_result(self):
        """The JSON returned to the booking page after a successful reservation.
        The add-on overrides this to attach a ``pay_url`` for paid services."""
        video_url = None
        if self.meeting_id:
            await self.fetch_related("meeting")
            video_url = self.meeting.meeting_link if self.meeting else None
        await self.fetch_related("appointment_type")
        appt_type = self.appointment_type
        return {
            "ok": True,
            "state": self.state,
            # The service's own note to a customer whose booking is confirmed.
            "confirmation_message": (
                (appt_type.confirmation_message or "") if appt_type and self.state == "Confirmed" else ""
            ),
            "manage_url": f"/book/manage/{self.public_token}",
            "location": self.location or "",
            "video_url": video_url,
            "needs_confirmation": self.state == "Draft",
        }

    # ------------------------------------------------------------------ confirm
    async def action_confirm(self):
        if self.state == "Confirmed":
            return
        if self.state == "Cancelled":
            # Re-validate the slot is still free before un-cancelling.
            await self._reserve_slot(self.staff_id, self.start_time, self.end_time, exclude_id=self.id)
        await self.update(state="Confirmed", confirmed_on=_now_utc(), cancelled_on=None, cancel_reason=None)
        await self._ensure_meeting()
        await self._send_confirmation()

    async def _ensure_meeting(self):
        """Create the calendar Meeting for this appointment if it doesn't have one.
        The Meeting is the reused seam for calendar entry, reminders, video links
        and (when the integration is on) Google Calendar sync."""
        if self.meeting_id:
            return
        await self.fetch_related("appointment_type", "staff", "customer")
        appt_type = self.appointment_type
        Meeting = get_model("Meeting")
        reminder = await get_model("Configuration").get_config("appointments_reminder_minutes")
        try:
            reminder = int(reminder)
        except (TypeError, ValueError):
            reminder = 60
        vals = {
            "name": self.name or (appt_type.name if appt_type else "Appointment"),
            "description": self.message or "",
            "start_time": self.start_time,
            "end_time": self.end_time,
            "organizer": self.staff_id,
            "company": self.company_id,
            "location": appt_type.location if appt_type else None,
            "reminder_minutes": reminder,
            # The meeting makes its own link on create, from the company's video provider.
            "video_call": bool(appt_type and appt_type.location_type == "Video Call"),
            # The customer already gets the appointment's own confirmation, reschedule and
            # cancellation emails (with a calendar file); a meeting invitation on top would
            # tell them everything twice.
            "send_invitations": False,
        }
        if self.customer_id:
            vals["attendees"] = [["link", self.customer_id]]
        # Elevated: the meeting is the STAFF MEMBER's (they organise it), booked by whoever
        # confirms — a receptionist need not hold the calendar app, and could not read back
        # a meeting that is someone else's even if they did.
        with elevate():
            meeting = (await Meeting.create([vals]))[0]
            location = meeting.meeting_link or (appt_type.location if appt_type else None)
            # Linking it is part of the same system step — the link's target is checked by
            # reading it, which the person confirming may not do.
            await self.update(meeting=meeting.id, location=location)

    # ------------------------------------------------------------- guest changes
    async def guest_may_change(self):
        """Whether the guest may still cancel or reschedule from their manage link.

        The one rule the manage page reads and the guest endpoints enforce: the booking is
        still open (Draft/Confirmed — never one already delivered, missed or cancelled) and
        it starts beyond the service's minimum notice. A change inside that window — or
        after the fact, which with paid bookings would refund a service already given —
        goes through the business, not a link.
        """
        if self.state not in ("Draft", "Confirmed"):
            return False
        await self.fetch_related("appointment_type")
        notice_hours = self.appointment_type.min_notice_hours if self.appointment_type else 0
        cutoff = _now_utc() + timedelta(hours=max(0, notice_hours))
        return self._as_naive_utc(self.start_time) > cutoff

    # ------------------------------------------------------------------ cancel
    async def action_cancel(self, reason=None):
        if self.state == "Cancelled":
            return
        await self._pre_cancel()
        await self.update(state="Cancelled", cancelled_on=_now_utc(), cancel_reason=reason)
        if self.meeting_id:
            # Elevated for the reason _ensure_meeting is: the meeting is the STAFF MEMBER's,
            # created by the system on confirmation, and whoever cancels the booking (a
            # receptionist, the guest's own link) need not hold the calendar app — without
            # this, cancelling a confirmed appointment failed for them on the Meeting ACL.
            with elevate():
                await self.fetch_related("meeting")
                if self.meeting:
                    # Deleting the Meeting also removes the synced Google Calendar event.
                    await self.meeting.delete()
                # Unlinking is the same system step (writing the link reads its target).
                await self.update(meeting=None)
        await self._send_cancellation()

    async def _pre_cancel(self):
        """Seam run before a cancellation is recorded. No-op in the base app; the
        ``appointments_ecommerce`` add-on overrides it to refund a paid booking."""
        return

    # --------------------------------------------------------------- reschedule
    async def action_reschedule(self, new_start, staff=None):
        """Move this appointment to a new (validated) slot, keeping the same guest.
        ``new_start`` is a UTC datetime/ISO string; ``staff`` optionally re-assigns."""
        await self.fetch_related("appointment_type", "staff")
        appt_type = self.appointment_type
        if not appt_type:
            raise UserError("This appointment has no service and can't be rescheduled.")
        target_staff = staff or self.staff
        member, end = await appt_type.resolve_booking_slot(new_start, staff=target_staff)
        if not member:
            raise UserError("That slot is no longer available. Please pick another.")
        new_start = self._as_naive_utc(new_start)
        await self._reserve_slot(member.id, new_start, end, exclude_id=self.id)
        # The meeting follows, and the customer is emailed the new time, in update().
        await self.update(staff=member.id, start_time=new_start, end_time=end)
        return True

    # -------------------------------------------------------------- state moves
    async def action_mark_completed(self):
        await self.update(state="Completed")

    async def action_mark_no_show(self):
        await self.update(state="No Show")

    async def action_view_meeting(self):
        if not self.meeting_id:
            raise UserError("No calendar meeting is linked to this appointment yet.")
        return await get_action(model="Meeting", global_filter=f"Q(id__eq={self.meeting_id})")

    # -------------------------------------------------------------------- emails
    async def _send_confirmation(self):
        await self.fetch_related("appointment_type")
        await self._send_guest_email(
            subject_kind="confirmed",
            heading=t("Your appointment is confirmed"),
            intro=t("Your booking is confirmed. The details are below."),
            note=self.appointment_type.confirmation_message if self.appointment_type else None,
        )

    async def _send_cancellation(self):
        await self._send_guest_email(
            subject_kind="cancelled",
            heading=t("Your appointment was cancelled"),
            intro=t("This appointment has been cancelled. You're welcome to book again any time."),
            include_ics=False,
        )

    async def _send_rescheduled(self):
        await self._send_guest_email(
            subject_kind="rescheduled",
            heading=t("Your appointment was rescheduled"),
            intro=t("Your appointment has moved to a new time. The updated details are below."),
        )

    async def _send_guest_email(self, subject_kind, heading, intro, include_ics=True, note=None):
        """Email the guest a confirmation/cancellation/reschedule note with an
        optional calendar (.ics) attachment and a link to manage their booking."""
        email = self.customer_email
        if not email:
            await self.fetch_related("customer")
            email = self.customer.email if self.customer else None
        if not email:
            return
        await self.fetch_related("appointment_type", "staff", "customer")
        appt_type = self.appointment_type
        base_url = await get_base_url()
        manage_link = f"{base_url}/book/manage/{self.public_token}"

        when = self._local_display()
        loc_line = ""
        if self.location:
            label = t("Join") if (appt_type and appt_type.location_type == "Video Call") else t("Location")
            loc_line = f"<p><strong>{label}:</strong> {html_escape(self.location)}</p>"
        staff_line = f"<p><strong>{t('With')}:</strong> {html_escape(self.staff.name or '')}</p>" if self.staff else ""
        # The service's Confirmation Message — text the business typed, so escaped.
        note_html = (
            "<p>" + html_escape(note).replace("\n", "<br>") + "</p>" if note and note.strip() else ""
        )

        # Every value is escaped: the customer's name is what they typed into the public
        # booking page, and this HTML goes out under the business's name.
        body = (
            f"<p>{t('Hello')} {html_escape(self.customer_name or '')},</p>"
            f"<p>{intro}</p>"
            f"<p><strong>{html_escape(appt_type.name if appt_type else 'Appointment')}</strong></p>"
            f"<p><strong>{t('When')}:</strong> {when}</p>"
            f"{staff_line}{loc_line}"
            f"{note_html}"
            f'<p><a href="{manage_link}">{t("Reschedule or cancel")}</a></p>'
        )

        attachments = []
        if include_ics and self.state != "Cancelled":
            import base64 as _b64
            ics = self._build_ics(manage_link)
            attachment = await get_model("Attachment").create(
                name="appointment.ics",
                base64=_b64.b64encode(ics.encode("utf-8")).decode("ascii"),
            )
            attachments.append(attachment[0] if hasattr(attachment, "__getitem__") else attachment)

        Message = get_model("Message")
        await Message.queue_email(
            author=self.staff,
            contact_emails=[email],
            subject=f"{heading}: {appt_type.name if appt_type else 'Appointment'}",
            body=body,
            attachments=attachments or None,
            layout="Branded",
        )

    def _local_display(self):
        """The start, for the person reading it: in the zone the customer booked in (else
        the service's), written in the reader's own form and language, zone named.

        This text goes into the confirmation email, the manage-booking page and the sale
        line, so it reaches the customer — `%A %d %B` used to give them English weekday and
        month names whatever language they booked in.
        """
        start = self._as_naive_utc(self.start_time)
        appt_type = self.appointment_type
        tz = appt_type.display_zone(self.customer_timezone) if appt_type else None
        zone_name = tz.zone if tz is not None else "UTC"
        return f"{readable_datetime(start, tz=tz, date_style='full')} ({zone_name})"

    def _build_ics(self, manage_link):
        """The appointment as a calendar file, through the shared iCalendar builder.

        The UID is the booking's own, so a reschedule email's file replaces the event the
        confirmation added; SEQUENCE is the minute it was written, so each later file
        outranks every earlier one without a counter to keep."""
        appt_type = self.appointment_type
        now = _now_utc()
        return build_ics(
            method="PUBLISH",
            uid=f"appt-{self.id}-{self.public_token}@fullfinity",
            sequence=int((now - datetime(2020, 1, 1)).total_seconds() // 60),
            start=self._as_naive_utc(self.start_time),
            end=self._as_naive_utc(self.end_time),
            summary=appt_type.name if appt_type else t("Appointment"),
            description=t("Manage your booking: {link}", link=manage_link),
            location=self.location or "",
            stamp=now,
        )
