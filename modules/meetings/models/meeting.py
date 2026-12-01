# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime, timezone, timedelta, date
import base64
import logging
import secrets
from dateutil.parser import isoparse
from dateutil.relativedelta import relativedelta

from fullfinity.modules.core.ics import build_ics, rrule_for

logger = logging.getLogger(__name__)

# Hard safety cap on how many occurrences a single series can generate.
_MAX_OCCURRENCES = 366

# What an attendee has to be told about. Moving the meeting (or the series it repeats on)
# asks everyone again; a new place or link is an update that keeps their answers. A new
# title or agenda is not news worth an email.
_TIME_FIELDS = ("start_time", "end_time", "all_day")
_SERIES_FIELDS = ("recurrence", "recurrence_interval", "recurrence_count", "recurrence_end")
_PLACE_FIELDS = ("location", "meeting_link")

# The public Jitsi service, used when a company has not named its own server.
_DEFAULT_JITSI_SERVER = "https://meet.jit.si"

# A meeting written by a calendar sync was arranged in THAT calendar, which has already
# invited its attendees — inviting them again from here would be a second invitation.
_NO_INVITATION_CTX = ("meeting_skip_invitations", "from_google", "from_microsoft")

RSVP_ANSWERS = ["Accepted", "Declined", "Tentative"]
_PARTSTAT = {
    "Needs Action": "NEEDS-ACTION",
    "Accepted": "ACCEPTED",
    "Declined": "DECLINED",
    "Tentative": "TENTATIVE",
}
# An attendee's answer as their calendar writes it (iTIP REPLY), back to ours. NEEDS-ACTION
# and DELEGATED are not answers this invitation records.
_ANSWER_FOR_PARTSTAT = {"ACCEPTED": "Accepted", "DECLINED": "Declined", "TENTATIVE": "Tentative"}


class Meeting(Model):
    _verbose_name = "Meeting"
    _track = True
    _collaborate = True
    _follow_fields = ["organizer", "attendees"]
    name = Char(
        description="Meeting Title",
        max_length=200,
        required=True,
        hint="Provide a concise title for the meeting",
    )
    description = Text(
        description="Meeting Description",
        hint="Detailed agenda or notes for the meeting",
    )
    start_time = Datetime(description="Start Time", required=True, default=lambda self: self.get_start_time())
    # An hour after the start unless a later end is given (compute_end_time).
    end_time = Datetime(
        description="End Time", required=True,
        calculate="compute_end_time", store=True, readonly=False,
    )
    all_day = Boolean(description="All Day")
    attendees = ManyToMany(
        "Contact",
        related_name="meetings",
        description="Attendees",
        through="FkMeetingAttendee",
        hint="Users invited to the meeting",
    )
    location = Char(
        description="Meeting Location",
        max_length=255,
        hint="Physical or virtual location of the meeting",
        searchable=True,
    )
    meeting_link = Char(url=True,
        description="Meeting Link",
        max_length=500,
        hint="Link to the virtual meeting (if applicable)",
    )
    video_call = Boolean(
        description="Video Call",
        hint="Create a video link for this meeting when it is saved, from the video provider "
        "chosen in Meetings settings. A link you type in yourself is kept.",
    )
    organizer = ManyToOne(
        "User",
        related_name="organized_meetings",
        description="Organizer",
        on_delete="SET NULL",
        default=lambda self: self._default_organizer(),
        hint="The user who owns/organizes this meeting.",
    )
    company = ManyToOne(
        "Company",
        related_name="meetings",
        description="Company",
        required=True,
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )

    # === Reminders ===
    reminder_minutes = Integer(
        default=0,
        description="Remind Before (min)",
        hint="Email attendees this many minutes before the start. 0 = no reminder.",
    )
    reminder_sent = Boolean(
        default=False,
        description="Reminder Sent",
        hint="Set once the reminder has been emailed, so it fires only once.",
    )

    # === Attendance ===
    accepted_count = Integer(
        default=0,
        description="Accepted",
        aggregate=Count("meeting_attendees", filter=Q(status="Accepted")),
        store=False,
        hint="Number of attendees who have accepted.",
    )
    declined_count = Integer(
        default=0,
        description="Declined",
        aggregate=Count("meeting_attendees", filter=Q(status="Declined")),
        store=False,
    )
    tentative_count = Integer(
        default=0,
        description="Maybe",
        aggregate=Count("meeting_attendees", filter=Q(status="Tentative")),
        store=False,
        hint="Number of attendees who answered maybe.",
    )
    attendee_responses = JSON(
        description="Responses",
        calculate="compute_attendee_responses",
        store=False,
        hint="Each attendee and how they answered the invitation.",
    )

    # === Invitations ===
    send_invitations = Boolean(
        default=True,
        description="Email Invitations",
        hint="Email each attendee an invitation they can add to their calendar and answer — and "
        "tell them when the time, place or link changes, or the meeting is cancelled.",
    )
    # The invitation's identity in the attendees' calendars (iCalendar UID): every later
    # update or cancellation names it, so their calendar replaces the event rather than
    # adding a second one. Occurrences of a series use their series' one.
    ical_uid = Char(max_length=64, description="Calendar Event ID", readonly=True)
    # Bumped each time the attendees have to be told something changed (iCalendar SEQUENCE):
    # a calendar ignores an update whose number is not higher than the one it holds.
    invitation_sequence = Integer(default=0, description="Invitation Revision", readonly=True)
    # The slot an occurrence was generated for (iCalendar RECURRENCE-ID) — kept when the
    # occurrence is moved, so the attendees' calendars know which one of the series moved.
    recurrence_origin_start = Datetime(description="Original Start", readonly=True)

    # === Recurrence ===
    recurrence = Selection(
        choices=["None", "Daily", "Weekly", "Monthly"],
        default="None",
        description="Repeat",
        hint="Repeat this meeting on a schedule. Occurrences are generated as linked Meetings.",
    )
    recurrence_interval = Integer(
        default=1,
        description="Repeat Every",
        hint="Interval between occurrences, e.g. every 2 weeks.",
    )
    recurrence_count = Integer(
        nullable=True,
        description="Number of Occurrences",
        hint="Total occurrences including the first. Use this or an end date.",
    )
    recurrence_end = Date(
        description="Repeat Until",
        hint="Stop generating occurrences after this date. Use this or a count.",
    )
    recurrence_parent = ManyToOne(
        "Meeting",
        related_name="recurrence_occurrences",
        on_delete="CASCADE",
        description="Recurring Series",
        hint="The master meeting this occurrence belongs to.",
    )

    async def update(cls, records, **vals):
        # A reminder belongs to a start time. Moving the meeting, or changing how long before
        # it to remind, re-arms it — otherwise a meeting rescheduled after its reminder went
        # out is never reminded about again (the guard below still says "sent").
        # Only an actual change counts: a save that sends the same start back must not re-send
        # a reminder that already went out for it.
        if ("start_time" in vals or "reminder_minutes" in vals) and "reminder_sent" not in vals:
            def moved(meeting):
                if "start_time" in vals and _as_utc(vals["start_time"]) != _as_utc(meeting.start_time):
                    return True
                return "reminder_minutes" in vals and vals["reminder_minutes"] != meeting.reminder_minutes

            rearm = [m for m in records if m.reminder_sent and moved(m)]
            if rearm:
                await super().update(rearm, reminder_sent=False)

        if _invitations_suppressed(records):
            result = await super().update(records, **vals)
            if vals.get("video_call"):
                for meeting in records:
                    await meeting._provide_video_link()
            return result

        # What the attendees have to be told, decided against the values BEFORE the write.
        retimed = [m for m in records if _changes(m, vals, _TIME_FIELDS + _SERIES_FIELDS)]
        revised = retimed + [
            m for m in records if m not in retimed and _changes(m, vals, _PLACE_FIELDS)
        ]
        # Switching the video call on — or clearing a video call's link — gives the meeting a
        # (new) link below: a new place, which the attendees are told about like any other.
        gaining_link = [
            m for m in records
            if ("video_call" in vals or "meeting_link" in vals)
            and vals.get("video_call", m.video_call)
            and not vals.get("meeting_link", m.meeting_link)
        ]
        revised += [m for m in gaining_link if m not in revised]
        switched_on = [
            m for m in records if vals.get("send_invitations") is True and not m.send_invitations
        ]
        Attendee = get_model("FkMeetingAttendee")
        before = {}
        if "attendees" in vals:
            for row in await Attendee.filter(meeting__in=[m.id for m in records]).all():
                before.setdefault(row.meeting_id, {})[row.contact_id] = row.invited_sequence

            # A removed attendee is told BEFORE the write: their attendee row (which the
            # cancellation is rendered from, in their language) goes with it.
            for meeting in records:
                was = before.get(meeting.id, {})
                removed = [
                    cid for cid in _removed_by(vals["attendees"], set(was))
                    if was.get(cid) is not None
                ]
                if removed and meeting.send_invitations and not _is_over(meeting):
                    await meeting._send_cancellations(contact_ids=removed)

        result = await super().update(records, **vals)
        for meeting in gaining_link:
            await meeting._provide_video_link()

        for meeting in revised:
            await super().update([meeting], invitation_sequence=meeting.invitation_sequence + 1)
        if retimed:
            # A new time is a new question: answers given for the old one no longer hold.
            await Attendee.filter(meeting__in=[m.id for m in retimed]).update(
                status="Needs Action", responded_at=None,
            )

        for meeting in records:
            if not meeting.send_invitations or _is_over(meeting):
                continue
            if meeting in revised or meeting in switched_on:
                await meeting._send_invitations()
            elif "attendees" in vals:
                now = {
                    row.contact_id
                    for row in await Attendee.filter(meeting=meeting.id).all()
                }
                added = now - set(before.get(meeting.id, {}))
                if added:
                    await meeting._send_invitations(contact_ids=added)
        return result

    async def create(cls, records):
        result = await super().create(records)
        # The calendar identity is minted once, here — never derived from the id, so two
        # databases on one host cannot hand a calendar the same event.
        for meeting in result:
            if not meeting.ical_uid:
                await super().update([meeting], ical_uid=_new_uid())
        # Before the invitations: the link is what an attendee of a video call needs most.
        for meeting in result:
            await meeting._provide_video_link()
        if not _invitations_suppressed(result):
            for meeting in result:
                if meeting.send_invitations and not _is_over(meeting):
                    await meeting._send_invitations()
        return result

    async def delete(cls, records):
        # Cancelling is deleting: everyone who was invited (and has not already said no) is
        # told, and their calendar drops the event. A series' master cancels the whole series.
        if not _invitations_suppressed(records):
            for meeting in records:
                if meeting.send_invitations and not _is_over(meeting):
                    await meeting._send_cancellations()
        return await super().delete(records)

    # ------------------------------------------------------------------ invitations
    @Model.calculate("meeting_attendees", "meeting_attendees__status")
    async def compute_attendee_responses(self):
        """Each attendee and their answer, as rows for the form's Responses list.

        One query for the whole page of meetings, not one per meeting."""
        ids = [m.id for m in self if m.id]
        rows_by_meeting = {}
        if ids:
            rows = (
                await get_model("FkMeetingAttendee")
                .filter(meeting__in=ids)
                .prefetch_related("contact")
                .order_by("id ASC")
                .all()
            )
            for row in rows:
                rows_by_meeting.setdefault(row.meeting_id, []).append({
                    "id": row.id,
                    "name": row.contact.name if row.contact else "",
                    "email": (row.contact.email or "") if row.contact else "",
                    "status": row.status or "Needs Action",
                    "invited": row.invited_sequence is not None,
                })
        for meeting in self:
            meeting.attendee_responses = rows_by_meeting.get(meeting.id, [])

    async def action_send_invitations(self):
        """Email the invitation to every attendee who doesn't have the current one yet.

        The explicit door — works whether or not Email Invitations is on, and sends nothing
        to someone already holding the latest version, so pressing it twice is harmless."""
        if _is_over(self):
            raise UserError(t("This meeting is over, so there is nothing to invite anyone to."))
        with elevate():
            has_guests = bool(await self._invitation_rows())
        if not has_guests:
            raise UserError(t("Add attendees to the meeting first — there is nobody to invite yet."))
        sent, skipped = await self._send_invitations(report=True)
        if sent:
            message = t_plural("Invitation sent to {count} attendee.",
                               "Invitation sent to {count} attendees.", count=sent)
        else:
            message = t("Every attendee with an email address already has the latest invitation.")
        if skipped:
            message += " " + t_plural("{count} attendee has no email address.",
                                      "{count} attendees have no email address.", count=skipped)
        color = "orange" if skipped else ("green" if sent else "blue")
        return {"type": "notify", "color": color, "message": message}

    async def _series_master(self):
        if self.recurrence_parent_id:
            return await get_model("Meeting").filter(id=self.recurrence_parent_id).first()
        return None

    async def _calendar_uid(self):
        """The iCalendar UID — the series' for an occurrence, minted on first use for a
        meeting that predates invitations."""
        master = await self._series_master()
        owner = master or self
        if not owner.ical_uid:
            owner.ical_uid = _new_uid()
            await get_model("Meeting").filter(id=owner.id).update(ical_uid=owner.ical_uid)
        return owner.ical_uid

    async def _invitation_rows(self, contact_ids=None):
        """The attendee rows this meeting emails: never the organizer (it is their meeting),
        and each with its own response token."""
        await self.fetch_related("organizer")
        organizer_contact = None
        if self.organizer:
            await self.organizer.fetch_related("contact")
            organizer_contact = self.organizer.contact_id
        Attendee = get_model("FkMeetingAttendee")
        query = Attendee.filter(meeting=self.id)
        if contact_ids is not None:
            query = query.filter(contact__in=list(contact_ids))
        rows = await query.prefetch_related("contact").order_by("id ASC").all()
        rows = [r for r in rows if r.contact and r.contact_id != organizer_contact]
        for row in rows:
            if not row.rsvp_token:
                row.rsvp_token = _new_token()
                await Attendee.filter(id=row.id).update(rsvp_token=row.rsvp_token)
        return rows

    async def _send_invitations(self, contact_ids=None, report=False):
        """Invite (or update) every attendee not yet holding the current revision.

        `contact_ids` narrows it to those attendees — a newly added one — so the others are
        not emailed again for nothing. Returns the number sent, or (sent, skipped for having
        no address) when `report` is set."""
        with elevate():
            rows = [
                row for row in await self._invitation_rows(contact_ids)
                if row.invited_sequence != self.invitation_sequence
            ]
            sent = skipped = 0
            for row in rows:
                if not row.contact.email:
                    skipped += 1
                    continue
                kind = "invite" if row.invited_sequence is None else "update"
                await self._email_attendee(row, kind)
                await get_model("FkMeetingAttendee").filter(id=row.id).update(
                    invited_sequence=self.invitation_sequence,
                )
                sent += 1
        return (sent, skipped) if report else sent

    async def _send_cancellations(self, contact_ids=None):
        """Tell invited attendees the meeting (or their place in it) is cancelled. Someone
        never invited is never told; someone who declined already knows."""
        with elevate():
            rows = [
                row for row in await self._invitation_rows(contact_ids)
                if row.invited_sequence is not None and row.status != "Declined" and row.contact.email
            ]
            for row in rows:
                await self._email_attendee(row, "cancel")
        return len(rows)

    async def _build_ics(self, method, attendee_rows):
        master = await self._series_master()
        # ORGANIZER is where the attendees' calendars send their Yes / No / Maybe (never to a
        # Reply-To), so it names the mailbox this install reads — the answer is then recorded
        # by `record_calendar_reply`. The organizer's own address only when no incoming
        # server is set up: their answers then reach the organizer as email, unrecorded.
        organizer = None
        if self.organizer:
            with elevate():  # the mail server settings are an admin's to read, not the organizer's
                inbound = await get_model("IncomingMailServer").inbound_address(self.company_id)
            organizer = (self.organizer.name, inbound or self.organizer.email)
        return build_ics(
            method=method,
            uid=await self._calendar_uid(),
            # A cancellation outranks the version it cancels.
            sequence=self.invitation_sequence + (1 if method == "CANCEL" else 0),
            start=_as_utc(self.start_time),
            end=_as_utc(self.end_time),
            all_day=bool(self.all_day),
            summary=self.name,
            description=_plain(self.description),
            location=self.location or self.meeting_link or "",
            url=self.meeting_link or "",
            organizer=organizer,
            attendees=[
                (r.contact.name, r.contact.email, _PARTSTAT.get(r.status, "NEEDS-ACTION"))
                for r in attendee_rows
            ],
            rrule=None if master else rrule_for(
                self.recurrence, self.recurrence_interval, self.recurrence_count, self.recurrence_end,
            ),
            recurrence_id=(
                _as_utc(self.recurrence_origin_start or self.start_time) if master else None
            ),
        )

    async def _email_attendee(self, row, kind):
        """One email to one attendee, in their own language, with the calendar file.

        `kind` is "invite", "update" or "cancel". The wording lives in the shipped
        `meeting_invitation_email` template, so a business can rewrite it."""
        from fullfinity.engine.jinja_filters import get_contact_language_settings, get_language_locale

        template = await get_model("EmailTemplate").filter(identifier="meeting_invitation_email").first()
        if not template:
            logger.warning("The meeting invitation template is missing; meeting %s sent no invitation.", self.id)
            return
        await self.fetch_related("organizer")
        await row.fetch_related("contact")
        contact = row.contact
        env = env_ctx.get()
        _date_format, language_id = await get_contact_language_settings(env, contact.id)
        code, _direction = await get_language_locale(env, language_id=language_id)
        token = language_ctx.set(code)
        try:
            when = await self.invitation_when()
        finally:
            language_ctx.reset(token)
        base_url = await get_base_url()
        master = await self._series_master()
        rendered = await template.render_template(
            template,
            "FkMeetingAttendee",
            row.id,
            extra_context={
                "kind": kind,
                "recipient_name": contact.name or "",
                "meeting_name": self.name or "",
                "when": when,
                "location": self.location or "",
                "meeting_link": self.meeting_link or "",
                "organizer_name": self.organizer.name if self.organizer else "",
                "agenda": self.description or "",
                "repeats": bool(rrule_for(
                    self.recurrence, self.recurrence_interval, self.recurrence_count, self.recurrence_end,
                )) and not master,
                "rsvp_url": f"{base_url}/meeting/rsvp/{row.rsvp_token}",
                "status": row.status or "Needs Action",
            },
        )
        all_rows = await self._invitation_rows()
        method = "CANCEL" if kind == "cancel" else "REQUEST"
        ics = await self._build_ics(method, all_rows if kind != "cancel" else [row])
        attachment = (await get_model("Attachment").create(
            name="invite.ics" if kind != "cancel" else "cancel.ics",
            base64=base64.b64encode(ics.encode("utf-8")).decode("ascii"),
        ))[0]
        await get_model("Message").queue_email(
            author=self.organizer,
            contact_emails=[contact.email],
            subject=rendered["subject"],
            body=rendered["content"],
            attachments=[attachment],
            layout="Branded",
            contacts=[contact],
            model="Meeting",
            document=self.id,
        )

    async def invitation_when(self):
        """When the meeting is, as an attendee reads it: in the current language, in the
        organizer's zone (the one it was arranged in) and labelled with it — an attendee
        has no zone of their own on record."""
        from fullfinity.engine.locale_format import resolve_timezone

        await self.fetch_related("organizer")
        zone = resolve_timezone(self.organizer.timezone if self.organizer else None)
        return _when_text(self, zone)

    async def respond_to_invitation(cls, token, answer):
        """Record an attendee's answer from their personal link. Returns the attendee row,
        or None for a token that names nobody.

        An answer to a series' invitation is the answer for the series: it is applied to the
        occurrences still ahead as well."""
        if answer not in RSVP_ANSWERS:
            raise UserError(t("That is not an answer this invitation accepts."))
        Attendee = get_model("FkMeetingAttendee")
        with elevate():
            row = await Attendee.filter(rsvp_token=token).prefetch_related("meeting", "contact").first() if token else None
            if not row or not row.meeting:
                return None
            await cls._record_answer(row, answer)
        return row

    async def _record_answer(cls, row, answer, series=True):
        """The one place an attendee's answer is written — from their link or from their own
        calendar (`record_calendar_reply`). `row` is a FkMeetingAttendee with `meeting` and
        `contact` fetched. With `series`, an answer on a series' master also answers the
        occurrences still ahead; an answer naming one occurrence passes False."""
        Attendee = get_model("FkMeetingAttendee")
        now = utc_now().replace(tzinfo=None)
        changed = row.status != answer
        await Attendee.filter(id=row.id).update(status=answer, responded_at=now)
        meeting = row.meeting
        if series and not meeting.recurrence_parent_id:
            upcoming = await get_model("Meeting").filter(
                recurrence_parent=meeting.id, start_time__gte=now,
            ).values_list("id", flat=True).all()
            if upcoming:
                await Attendee.filter(meeting__in=list(upcoming), contact=row.contact_id).update(
                    status=answer, responded_at=now,
                )
        if changed:
            name = row.contact.name if row.contact else ""
            note = {
                "Accepted": t("{name} accepted the invitation.", name=name),
                "Declined": t("{name} declined the invitation.", name=name),
                "Tentative": t("{name} might attend.", name=name),
            }[answer]
            await get_model("Message").create_message(
                body=note,
                subject=t("Invitation answered"),
                author=row.contact_id,
                message_type="Note",
                model="Meeting",
                document=meeting.id,
                contacts=[],
                attachments=[],
            )
        row.status = answer
        return row

    async def record_calendar_reply(cls, calendar, sender_email):
        """Record the answers in an iTIP REPLY — what Gmail, Outlook or Apple Calendar mails
        to the invitation's ORGANIZER when an attendee presses Yes / No / Maybe there.
        `calendar` is `core.ics.parse_ics` output; `sender_email` the email's From address.
        Returns the number of answers recorded (0: not ours, or refused).

        Who may answer: only the invited attendee, for themselves — the ATTENDEE line must
        name the address the email came FROM, and that address must be the attendee's own
        on this meeting. A reply naming an event we never sent (unknown UID) is ignored, and
        one answering an older revision than the attendee was last sent (a lower SEQUENCE
        — the meeting has moved since) is stale and ignored, as RFC 5546 has it.

        A reply about one occurrence of a series (RECURRENCE-ID) answers that occurrence
        only; a reply about the series answers it and the occurrences ahead, as the link does.
        """
        if (calendar or {}).get("method") != "REPLY":
            return 0
        sender = (sender_email or "").strip().lower()
        if not sender:
            return 0
        Meeting = get_model("Meeting")
        Attendee = get_model("FkMeetingAttendee")
        recorded = 0
        with elevate():
            for event in calendar.get("events") or []:
                uid = event.get("uid")
                if not uid:
                    continue
                master = await Meeting.filter(ical_uid=uid, recurrence_parent__isnull=True).first()
                if not master:
                    continue
                target, series = master, True
                rids = event.get("recurrence_ids") or []
                if rids:
                    target, series = await master._occurrence_at(rids), False
                    if target is None:
                        continue
                for address, partstat in event.get("attendees") or []:
                    answer = _ANSWER_FOR_PARTSTAT.get(partstat)
                    if not answer or address != sender:
                        continue
                    rows = await Attendee.filter(meeting=target.id).prefetch_related(
                        "meeting", "contact",
                    ).all()
                    row = next((
                        r for r in rows
                        if r.contact and (r.contact.email or "").strip().lower() == sender
                    ), None)
                    if row is None:
                        continue
                    if row.invited_sequence is not None and int(event.get("sequence") or 0) < row.invited_sequence:
                        continue
                    await cls._record_answer(row, answer, series=series)
                    recorded += 1
        return recorded

    async def _occurrence_at(self, instants):
        """The meeting of this series that the calendar names by RECURRENCE-ID: the series
        master itself (its first slot) or a generated occurrence, matched on the slot it was
        generated for — so an occurrence that has since moved is still found. `instants` are
        candidate naive-UTC datetimes, or a date for an all-day series."""
        candidates = [self] + await get_model("Meeting").filter(recurrence_parent=self.id).all()

        def slot(meeting):
            return _as_utc(meeting.recurrence_origin_start or meeting.start_time)

        for instant in instants:
            for meeting in candidates:
                at = slot(meeting)
                if at is None:
                    continue
                if isinstance(instant, datetime):
                    if at == _as_utc(instant):
                        return meeting
                elif at.date() == instant:
                    return meeting
        return None

    @Model.validate("recurrence", "recurrence_interval")
    def validate_recurrence(self):
        if self.recurrence and self.recurrence != "None":
            if (self.recurrence_interval) < 1:
                raise ValidationError("Repeat interval must be at least 1.")

    async def action_generate_recurrences(self):
        """(Re)generate the concrete occurrences for this recurring meeting.

        Each occurrence is a Meeting copy with a shifted time window, linked back to
        this master via recurrence_parent. The master itself is occurrence #1.
        Bounded by recurrence_count and/or recurrence_end (whichever is hit first),
        and a hard safety cap.
        """
        if not self.recurrence or self.recurrence == "None":
            raise UserError("This meeting is not recurring.")
        if not self.recurrence_count and not self.recurrence_end:
            raise UserError("Set a number of occurrences or an end date for the recurrence.")
        if self.recurrence_parent_id:
            raise UserError("Generate occurrences from the series master, not an occurrence.")

        Meeting = get_model("Meeting")

        # Clear any previously generated occurrences so this is idempotent. Quietly: the
        # series invitation (its RRULE) is what the attendees' calendars hold, so replacing
        # the generated rows is not a cancellation anybody needs to hear about.
        for existing in await Meeting.filter(recurrence_parent=self).all():
            await existing.with_ctx(meeting_skip_invitations=True).delete()

        start = isoparse(self.start_time) if isinstance(self.start_time, str) else self.start_time
        end = isoparse(self.end_time) if isinstance(self.end_time, str) else self.end_time
        duration = (end - start) if end else timedelta(hours=1)

        interval = max(1, self.recurrence_interval or 1)
        step = {
            "Daily": relativedelta(days=interval),
            "Weekly": relativedelta(weeks=interval),
            "Monthly": relativedelta(months=interval),
        }[self.recurrence]

        end_date = self.recurrence_end
        # Master is occurrence #1, so we generate up to count-1 children.
        max_children = (self.recurrence_count - 1) if self.recurrence_count else _MAX_OCCURRENCES
        max_children = min(max_children, _MAX_OCCURRENCES)

        await self.fetch_related("attendees")
        attendee_cmds = [["link", a.id] for a in (self.attendees or [])]

        occ_start = start
        created = 0
        while created < max_children:
            occ_start = occ_start + step
            if end_date and occ_start.date() > end_date:
                break
            occurrence = (await Meeting.create(
                ctx={"meeting_skip_invitations": True},
                name=self.name,
                description=self.description,
                start_time=occ_start,
                end_time=occ_start + duration,
                all_day=self.all_day,
                reminder_minutes=self.reminder_minutes,
                location=self.location,
                meeting_link=self.meeting_link,
                recurrence="None",
                recurrence_parent=self,
                recurrence_origin_start=occ_start,
                send_invitations=self.send_invitations,
                attendees=attendee_cmds,
            ))[0]
            # Each attendee already holds this occurrence through the series invitation; only
            # a later change to THIS occurrence (moving it) is news to them.
            await get_model("FkMeetingAttendee").filter(meeting=occurrence.id).update(invited_sequence=0)
            created += 1

        return {"type": "notify", "message": t_plural("Generated {count} occurrence.",
                                     "Generated {count} occurrences.", count=created)}

    async def action_view_series(self):
        """View all meetings in this occurrence's recurring series."""
        master_id = self.recurrence_parent_id or self.id
        return await get_action(
            model="Meeting",
            global_filter=f"Q(id__eq={master_id}) | Q(recurrence_parent__eq={master_id})",
        )

    def _default_organizer(self):
        """Default the organizer to the current user."""
        env = env_ctx.get()
        return env.user.id if (env and env.user) else None

    @staticmethod
    def _to_naive_utc(dt):
        """Normalize a stored/ISO datetime to naive UTC (how meeting times are stored)."""
        if dt is None:
            return None
        if isinstance(dt, str):
            dt = isoparse(dt)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt

    @staticmethod
    def merge_intervals(bands):
        """Merge overlapping/adjacent (start, end) datetime pairs into a sorted,
        minimal list. Shared by availability callers that combine busy windows."""
        merged = []
        for s, e in sorted((b for b in bands if b[0] and b[1] and b[1] > b[0]), key=lambda b: b[0]):
            if merged and s <= merged[-1][1]:
                if e > merged[-1][1]:
                    merged[-1] = (merged[-1][0], e)
            else:
                merged.append((s, e))
        return merged

    async def get_busy_intervals(cls, user, date_from, date_to):
        """Busy datetime windows for a resource (``User``) over ``[date_from, date_to)``,
        as a merged, sorted list of naive-UTC ``(start, end)`` tuples.

        This is the single availability seam every scheduler reuses. The base
        implementation returns the user's own meetings — the ones they organize or
        are an attendee of — that overlap the window. ``integration_google``
        overrides it to also merge the user's Google Calendar busy times (freeBusy),
        so a booking flow respects a staff member's real calendar without the
        booking app having to depend on Google.
        """
        if user is None or not date_from or not date_to:
            return []
        df = cls._to_naive_utc(date_from)
        dt = cls._to_naive_utc(date_to)
        Meeting = get_model("Meeting")

        window = Q(start_time__lt=dt) & Q(end_time__gt=df)
        organized = await Meeting.filter(Q(organizer=user.id) & window).all()

        # Meetings the user merely attends (via their linked Contact) also block them.
        await user.fetch_related("contact")
        attended = []
        if user.contact:
            attended = await Meeting.filter(Q(attendees__id=user.contact.id) & window).all()

        seen = set()
        bands = []
        for m in list(organized) + list(attended):
            if m.id in seen:
                continue
            seen.add(m.id)
            bands.append((cls._to_naive_utc(m.start_time), cls._to_naive_utc(m.end_time)))
        return cls.merge_intervals(bands)

    # ------------------------------------------------------------------ video link
    async def _provide_video_link(self):
        """Give this meeting its video link, if it asks for a video call and has none.

        Called on save, before any invitation is sent, so the invitation carries the link.
        The link is written with invitations suppressed: the save that asked for it decides
        who is told (a new link is a change of place there).
        """
        if not self.video_call or self.meeting_link:
            return
        link = await self._create_video_link(await self._video_provider())
        await self.with_ctx(meeting_skip_invitations=True).update(meeting_link=link)
        # The link is made on the server, after the user pressed Save — and the calendar's
        # dialog closes on save, so without this they would have to reopen the meeting to
        # find out what it is.
        client_notice(
            t("Video link for {meeting}: {link}", meeting=self.name, link=link),
            title=t("Video link created"),
            color="green",
            copy=link,
        )

    async def _video_provider(self):
        """Which provider makes this meeting's link: the company's choice, or — for
        Automatic — the first one the organizer has connected, else Jitsi."""
        provider = await get_model("Configuration").get_config("meeting_video_provider", self.company_id)
        if provider == "Automatic":
            return await self._automatic_video_provider()
        return provider

    async def _automatic_video_provider(self):
        """What Automatic resolves to. A calendar integration answers with its own provider
        when the organizer has connected it, and passes the question on otherwise."""
        return "Jitsi"

    async def _video_link_user(self):
        """Whose account a provider creates the link in: the organizer's (the meeting is
        theirs, and it is their calendar the event belongs in), else whoever is saving."""
        if self.organizer_id:
            with elevate():
                return await get_model("User").filter(id=self.organizer_id).first()
        return env_ctx.get().user

    async def _create_video_link(self, provider):
        """Create a link with `provider` and return it.

        Every provider module extends this: it answers for its own provider and passes any
        other on, so this base answers only for Jitsi — which needs no account or API: a
        room exists once someone opens its address. The room name is random, so a meeting
        cannot be found by guessing its address.
        """
        if provider != "Jitsi":
            raise UserError(t(
                "The video provider {provider} is not installed. Choose another under "
                "Meetings → Setup.",
                provider=provider,
            ))
        server = await get_model("Configuration").get_config("meeting_jitsi_server", self.company_id)
        server = (server or _DEFAULT_JITSI_SERVER).strip().rstrip("/")
        return f"{server}/{secrets.token_hex(12)}"

    async def set_attendee_status(self, contact, status):
        """Set an attendee's RSVP status (Needs Action / Accepted / Declined / Tentative)."""
        valid = ["Needs Action", "Accepted", "Declined", "Tentative"]
        if status not in valid:
            raise UserError(t("Invalid RSVP status '{status}'. Must be one of {valid}.", status=status, valid=valid))
        contact_id = contact if isinstance(contact, int) else contact.id
        FkMeetingAttendee = get_model("FkMeetingAttendee")
        link = await FkMeetingAttendee.filter(meeting=self.id, contact=contact_id).first()
        if not link:
            raise UserError("That contact is not an attendee of this meeting.")
        await link.update(status=status)
        return link

    async def cron_send_reminders(cls):
        """Email attendees a reminder for meetings starting within their reminder
        window. Each meeting is reminded once (reminder_sent guards re-runs)."""
        # Stored datetimes are naive (UTC), so compare with a naive UTC "now".
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        Message = get_model("Message")

        due = await cls.filter(
            reminder_minutes__gt=0,
            reminder_sent__eq=False,
            start_time__gte=now,
        ).all()

        sent = 0
        for meeting in due:
            start = meeting.start_time
            if isinstance(start, str):
                start = isoparse(start)
            if start.tzinfo is not None:
                start = start.replace(tzinfo=None)
            # Only fire once we're inside the reminder window before the start.
            if start - now > timedelta(minutes=meeting.reminder_minutes):
                continue

            await meeting.fetch_related("attendees", "organizer")
            for attendee in meeting.attendees or []:
                if attendee.email:
                    await _queue_reminder(Message, meeting, attendee, start)
            await meeting.update(reminder_sent=True)
            sent += 1
        return sent

    def get_start_time(self, _now=None):
        """Round current time to the next 30-minute interval."""
        dt = _now if _now is not None else datetime.now(timezone.utc)
        minute = dt.minute
        if minute == 0 or minute == 30:
            return dt.replace(second=0, microsecond=0)  # Already on a 30-minute mark
        return (dt + timedelta(minutes=(30 - minute % 30))).replace(second=0, microsecond=0)

    @Model.calculate("start_time")
    async def compute_end_time(self):
        """Default the end time to start + 1h, but never discard a valid end time: only
        derive it when the end is empty or no longer after the start (which would otherwise
        be an invalid range). Holds on every path — a meeting booked through the API or an
        integration with only its start gets the same hour the form proposes."""
        for meeting in self:
            start_time = _as_utc(meeting.start_time)
            end_time = _as_utc(meeting.end_time)
            if start_time is not None and (end_time is None or end_time <= start_time):
                meeting.end_time = start_time + timedelta(hours=1)
            else:
                meeting.end_time = meeting.end_time


def _as_utc(value):
    """A datetime as an aware UTC one. Values arrive as ISO strings from the UI but may
    already be datetimes when set in-process — handle both (isoparse handles "Z"); naive
    ones (loaded from the DB) are UTC, so a comparison never mixes naive and aware."""
    if not value:
        return None
    value = isoparse(value) if isinstance(value, str) else value
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _comparable(value):
    """A field value in one form for "did it change?": datetimes as aware UTC, dates as
    ISO text, blanks as None — the UI sends strings where the record holds objects."""
    if value in (None, "", False):
        return None if value is not False else False
    if isinstance(value, datetime):
        return _as_utc(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        try:
            parsed = isoparse(value)
        except (ValueError, OverflowError):
            return value
        if len(value) <= 10:
            return parsed.date().isoformat()
        return _as_utc(parsed)
    return value


def _changes(meeting, vals, fields):
    """Whether writing `vals` really changes any of `fields` on `meeting` — a save that
    sends the same values back is not news to anybody."""
    return any(
        name in vals and _comparable(vals[name]) != _comparable(_field_value(meeting, name))
        for name in fields
    )


def _field_value(meeting, name):
    # Explicit field map rather than dynamic attribute access (see CLAUDE.md).
    return {
        "start_time": meeting.start_time,
        "end_time": meeting.end_time,
        "all_day": meeting.all_day,
        "recurrence": meeting.recurrence,
        "recurrence_interval": meeting.recurrence_interval,
        "recurrence_count": meeting.recurrence_count,
        "recurrence_end": meeting.recurrence_end,
        "location": meeting.location,
        "meeting_link": meeting.meeting_link,
    }[name]


def _removed_by(commands, current):
    """The attendee ids a relational write removes from `current` — read off its commands
    (`unlink`/`delete`/`set`/`clear`), so the removed can be told before their row goes."""
    def ids(value):
        if isinstance(value, (list, tuple, set)):
            return {v.id if isinstance(v, Model) else v for v in value}
        return {value.id if isinstance(value, Model) else value}

    remaining = set(current)
    for command in commands or []:
        if not isinstance(command, (list, tuple)) or not command:
            continue
        verb = command[0]
        if verb in ("unlink", "delete") and len(command) > 1:
            remaining -= ids(command[1])
        elif verb == "set":
            remaining &= ids(command[1]) if len(command) > 1 else set()
        elif verb == "clear":
            remaining = set()
    return set(current) - remaining


def _invitations_suppressed(records):
    """True when the write comes from a path that must not email attendees: a calendar
    sync (that calendar invited them) or the series generator (the series invitation
    already covers every occurrence)."""
    return any(record.ctx.get(key) for record in records for key in _NO_INVITATION_CTX)


def _is_over(meeting):
    """A meeting that has ended invites nobody and cancels nothing."""
    end = _as_utc(meeting.end_time) or _as_utc(meeting.start_time)
    return end is not None and end < datetime.now(timezone.utc)


def _new_uid():
    return f"{secrets.token_hex(16)}@fullfinity"


def _new_token():
    return secrets.token_urlsafe(24)


def _plain(markup):
    from fullfinity.engine.utils import html_to_text

    return html_to_text(markup or "").strip()


def _when_text(meeting, zone):
    """When the meeting is, for an attendee's email, in the current language."""
    from fullfinity.engine.locale_format import readable_date

    start = _as_utc(meeting.start_time)
    if meeting.all_day:
        # Stored as the day itself (midnight); shifting it into a zone could move it a day.
        return readable_date(start.date(), style="full")
    return readable_datetime(start, tz=zone, with_zone=True, date_style="full")


class FkMeetingAttendee(Model):
    # Nothing locks: the status is the attendee's RSVP, which they may change at any time
    # from their answer link — no answer is final.
    _controlled_edits = []

    meeting = ManyToOne(
        "Meeting",
        related_name="meeting_attendees",
        description="Meeting",
        on_delete="CASCADE",
    )
    contact = ManyToOne(
        "Contact",
        related_name="attendee_meetings",
        description="Attendee",
        on_delete="CASCADE",
    )
    status = Selection(
        choices=["Needs Action", "Accepted", "Declined", "Tentative"],
        default="Needs Action",
        description="RSVP",
        hint="The attendee's response to the invitation.",
    )
    # The attendee's personal answer link (/meeting/rsvp/<token>): whoever holds the email
    # can answer for that one attendee of that one meeting, and nothing else.
    rsvp_token = Char(
        max_length=64, index=True, description="Response Token",
        default=lambda self: _new_token(),
    )
    responded_at = Datetime(description="Answered At")
    # The invitation revision this attendee was last emailed (blank: never invited). An
    # attendee already holding the meeting's current revision is never emailed it again.
    invited_sequence = Integer(nullable=True, description="Invited At Revision")


async def _queue_reminder(Message, meeting, attendee, start):
    """One reminder per attendee, written in THEIR language.

    A cron has no reader, so the email cannot follow "the current user": each attendee gets
    their own copy in their own language, with the start written in their form. The time
    is shown in the organizer's zone and labelled with it — that is the zone the meeting
    was arranged in, and an attendee has no zone of their own on record.
    """
    from fullfinity.engine.jinja_filters import get_contact_language_settings, get_language_locale
    from fullfinity.engine.locale_format import resolve_timezone
    from markupsafe import escape

    env = env_ctx.get()
    _date_format, language_id = await get_contact_language_settings(env, attendee.id)
    code, _direction = await get_language_locale(env, language_id=language_id)
    zone = resolve_timezone(meeting.organizer.timezone if meeting.organizer else None)
    token = language_ctx.set(code)
    try:
        when = readable_datetime(start, tz=zone, with_zone=True)
        body = t(
            "<p>Reminder — <strong>{name}</strong> starts at {when}.</p>",
            name=escape(meeting.name), when=escape(when),
        )
        if meeting.meeting_link:
            body += t(
                '<p>Join: <a href="{link}">{link}</a></p>', link=escape(meeting.meeting_link)
            )
        subject = t("Reminder: {name}", name=meeting.name)
    finally:
        language_ctx.reset(token)
    await Message.queue_email(
        author=meeting.organizer,
        contact_emails=[attendee.email],
        subject=subject,
        body=body,
        layout="Branded",
        contacts=[attendee],
        model="Meeting",
        document=meeting.id,
    )
