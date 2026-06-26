from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime, timezone, timedelta, date
from dateutil.parser import isoparse
from dateutil.relativedelta import relativedelta

# Hard safety cap on how many occurrences a single series can generate.
_MAX_OCCURRENCES = 366


class Meeting(Model):
    _verbose_name = "Meeting"
    _track = True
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
    end_time = Datetime(description="End Time", required=True, default=lambda self: self.get_end_time())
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
    )
    meeting_link = Char(
        description="Meeting Link",
        max_length=500,
        hint="Link to the virtual meeting (if applicable)",
    )
    organizer = ManyToOne(
        "User",
        related_name="organized_meetings",
        description="Organizer",
        on_delete="SET NULL",
        default=lambda self: self._default_organizer(),
        hint="The user who owns/organizes this meeting.",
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
        calculate="compute_response_counts",
        store=False,
        hint="Number of attendees who have accepted.",
    )
    declined_count = Integer(
        default=0,
        description="Declined",
        calculate="compute_response_counts",
        store=False,
    )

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

    @Model.validate("recurrence", "recurrence_interval")
    def validate_recurrence(self):
        if self.recurrence and self.recurrence != "None":
            if (self.recurrence_interval or 0) < 1:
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

        # Clear any previously generated occurrences so this is idempotent.
        for existing in await Meeting.filter(recurrence_parent=self).all():
            await existing.delete()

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
        attendee_cmds = [["L", a.id] for a in (self.attendees or [])]

        occ_start = start
        created = 0
        while created < max_children:
            occ_start = occ_start + step
            if end_date and occ_start.date() > end_date:
                break
            await Meeting.create(
                name=self.name,
                description=self.description,
                start_time=occ_start,
                end_time=occ_start + duration,
                all_day=self.all_day,
                location=self.location,
                meeting_link=self.meeting_link,
                recurrence="None",
                recurrence_parent=self,
                attendees=attendee_cmds,
            )
            created += 1

        return {"type": "notification", "message": f"Generated {created} occurrence(s)."}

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

    async def action_generate_video_link(self):
        """Generate a video-meeting link (Jitsi room) and store it on the meeting.

        Jitsi rooms are created on first join with no API/auth needed, so a stable
        per-meeting room URL is all we need.
        """
        import re

        slug = re.sub(r"[^a-z0-9]+", "-", (self.name or "meeting").lower()).strip("-") or "meeting"
        self.meeting_link = f"https://meet.jit.si/fullfinity-{self.id}-{slug}"
        await self.update(meeting_link=self.meeting_link)
        return self.meeting_link

    async def set_attendee_status(self, contact, status):
        """Set an attendee's RSVP status (Needs Action / Accepted / Declined / Tentative)."""
        valid = ["Needs Action", "Accepted", "Declined", "Tentative"]
        if status not in valid:
            raise UserError(f"Invalid RSVP status '{status}'. Must be one of {valid}.")
        contact_id = contact.id if hasattr(contact, "id") else contact
        FkMeetingAttendee = get_model("FkMeetingAttendee")
        link = await FkMeetingAttendee.filter(meeting=self.id, contact=contact_id).first()
        if not link:
            raise UserError("That contact is not an attendee of this meeting.")
        await link.update(status=status)
        return link

    @Model.calculate("attendees")
    async def compute_response_counts(self):
        FkMeetingAttendee = get_model("FkMeetingAttendee")
        for record in self:
            if not record.id:
                record.accepted_count = 0
                record.declined_count = 0
                continue
            record.accepted_count = await FkMeetingAttendee.filter(meeting=record.id, status="Accepted").count()
            record.declined_count = await FkMeetingAttendee.filter(meeting=record.id, status="Declined").count()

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
            emails = [c.email for c in (meeting.attendees or []) if c.email]
            if emails:
                await Message.queue_email(
                    author=meeting.organizer,
                    contact_emails=emails,
                    subject=f"Reminder: {meeting.name}",
                    body=f"<p>Reminder — <strong>{meeting.name}</strong> starts at {start:%Y-%m-%d %H:%M UTC}.</p>"
                    + (
                        f'<p>Join: <a href="{meeting.meeting_link}">{meeting.meeting_link}</a></p>'
                        if meeting.meeting_link
                        else ""
                    ),
                )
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

    def get_end_time(self, _now=None):
        """Round current time + 1 hour to the next 30-minute interval."""
        dt = (_now if _now is not None else datetime.now(timezone.utc)) + timedelta(hours=1)
        minute = dt.minute
        if minute == 0 or minute == 30:
            return dt.replace(second=0, microsecond=0)  # Already on a 30-minute mark
        return (dt + timedelta(minutes=(30 - minute % 30))).replace(second=0, microsecond=0)

    @Model.ui_effect("start_time")
    async def compute_end_time(self):
        """Default the end time to start + 1h, but never discard a valid
        user-set end time. Only (re)compute when end is empty or no longer
        after the start (which would otherwise be an invalid range)."""

        if self.start_time:
            # Values arrive as ISO strings from the UI but may already be datetimes
            # when set in-process — handle both. (isoparse handles "Z".)
            start_time = isoparse(self.start_time) if isinstance(self.start_time, str) else self.start_time
            end_time = None
            if self.end_time:
                end_time = isoparse(self.end_time) if isinstance(self.end_time, str) else self.end_time
            # Normalize naive datetimes (e.g. loaded from the DB) to UTC so the
            # comparison below never mixes offset-naive and offset-aware values.
            if start_time is not None and start_time.tzinfo is None:
                start_time = start_time.replace(tzinfo=timezone.utc)
            if end_time is not None and end_time.tzinfo is None:
                end_time = end_time.replace(tzinfo=timezone.utc)
            if end_time is None or end_time <= start_time:
                self.end_time = start_time + timedelta(hours=1)


class FkMeetingAttendee(Model):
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
