import uuid
from datetime import datetime, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class HelpdeskTicketType(Model):
    """Configurable ticket type (Question, Incident, …). A model, not a hard-coded
    Selection, so installs can add their own (per the Selection-vs-code rule)."""

    _verbose_name = "Helpdesk Ticket Type"
    name = Char(max_length=100, required=True, description="Name")


class HelpdeskTag(Model):
    _verbose_name = "Helpdesk Tag"
    name = Char(max_length=50, required=True, description="Name")
    color = Integer(default=0, description="Tag Color")


class HelpdeskTicket(Model):
    """A support ticket. Structurally a CRM lead with a built-in conversation: it
    opts into the generic chatter (`_collaborate`) and field-change tracking
    (`_track`); the customer thread, followers and notifications come for free."""

    _verbose_name = "Helpdesk Ticket"
    _collaborate = True
    _track = True
    _collaborate_contact = ["contact", "email"]

    name = Char(max_length=255, required=True, index=True, description="Subject")
    description = Text(description="Description")
    active = Boolean(default=True)

    contact = ManyToOne(
        "Contact",
        related_name="helpdesk_tickets",
        description="Customer",
        on_delete="SET NULL",
    )
    email = Char(max_length=255, description="Email")
    phone = Char(max_length=50, description="Phone")

    team = ManyToOne(
        "HelpdeskTeam",
        related_name="tickets",
        required=True,
        description="Team",
        on_delete="RESTRICT",
    )
    assigned_user = ManyToOne(
        "User",
        related_name="assigned_helpdesk_tickets",
        description="Assigned To",
        on_delete="SET NULL",
    )
    stage = ManyToOne(
        "HelpdeskStage",
        related_name="tickets",
        description="Stage",
        on_delete="RESTRICT",
    )

    priority = Selection(
        choices=["Low", "Medium", "High", "Urgent"],
        default="Low",
        max_length=20,
        description="Priority",
    )
    ticket_type = ManyToOne(
        "HelpdeskTicketType",
        related_name="tickets",
        description="Type",
        on_delete="SET NULL",
    )
    tags = ManyToMany(
        "HelpdeskTag",
        related_name="tickets",
        through="FkHelpdeskTicketTag",
        description="Tags",
    )
    channel = Selection(
        choices=["Email", "Portal", "Web", "Phone", "Chat"],
        default="Phone",
        max_length=20,
        description="Channel",
    )

    company = ManyToOne(
        "Company",
        related_name="helpdesk_tickets",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )

    closed_at = Datetime(description="Closed At")
    merged_into = ManyToOne(
        "HelpdeskTicket",
        related_name="merged_tickets",
        description="Merged Into",
        on_delete="SET NULL",
    )

    # ------------------------------------------------------------------ lifecycle
    async def create(cls, records):
        """Default the pipeline stage and route the ticket to an assignee."""
        Stage = get_model("HelpdeskStage")
        default_stage = None
        for vals in records:
            if not vals.get("stage") and not vals.get("stage_id"):
                if default_stage is None:
                    default_stage = await Stage.filter().order_by("sequence ASC").first()
                if default_stage:
                    vals["stage"] = default_stage

        result = await super().create(records)

        for ticket in result:
            await ticket._auto_assign()
            await ticket._maybe_acknowledge()
        return result

    async def update(cls, records, **vals):
        """Stamp/clear the core `closed_at` when the ticket moves in/out of a closing
        stage. (SLA resolution is handled by the helpdesk_sla extension; CSAT by
        helpdesk_csat — both re-detect the transition in their own update() override.)"""
        new_stage = None
        is_close = None
        if "stage" in vals and "closed_at" not in vals:
            new_stage = vals["stage"]
            if new_stage is not None and not isinstance(new_stage, Model):
                new_stage = await get_model("HelpdeskStage").filter(id=new_stage).first()
            if new_stage is not None:
                is_close = bool(new_stage.is_close)
                vals["closed_at"] = datetime.now() if is_close else None

        return await super().update(records, **vals)

    # ------------------------------------------------------------------- actions
    async def _auto_assign(self):
        """Assign via the team's policy if the ticket has no assignee yet."""
        if self.assigned_user:
            return
        await self.fetch_related("team")
        if not self.team:
            return
        assignee = await self.team.next_assignee()
        if assignee:
            await self.update(assigned_user=assignee)

    async def action_assign(self):
        """(Re)assign the ticket through its team's assignment policy."""
        await self.fetch_related("team")
        if not self.team:
            raise UserError("This ticket has no team to assign from.")
        assignee = await self.team.next_assignee()
        if assignee:
            await self.update(assigned_user=assignee)

    async def action_close(self):
        Stage = get_model("HelpdeskStage")
        close_stage = await Stage.filter(is_close=True).order_by("sequence ASC").first()
        if not close_stage:
            raise UserError("No closing stage is configured.")
        await self.update(stage=close_stage)

    async def action_reopen(self):
        Stage = get_model("HelpdeskStage")
        open_stage = await Stage.filter(is_close=False).order_by("sequence ASC").first()
        if not open_stage:
            raise UserError("No open stage is configured.")
        await self.update(stage=open_stage)

    async def merge_tickets(self, others):
        """Merge the given tickets into this one: link them and archive them."""
        for other in others:
            if other.id == self.id:
                continue
            await other.update(merged_into=self, active=False)

    # -------------------------------------------------- customer reply (any channel)
    async def register_customer_reply(self, message):
        """Called when a *customer* posts a public reply onto this ticket (portal or
        inbound email). Notifies the assignee and reopens the ticket if it was closed
        within the reopen window. One seam, every inbound channel."""
        await self.fetch_related("assigned_user", "stage")

        # Notify the assigned agent in-app (best-effort; never fail the reply). Same standard
        # notification shape as every other notifier — no hand-built payload here.
        if self.assigned_user_id:
            try:
                from fullfinity.engine.websocket import send_activity_update

                await send_activity_update(self.assigned_user_id, await message.notification_payload())
            except Exception:
                pass

        # Live-append to anyone *viewing* this ticket (an agent handling the chat), not just the
        # assignee/followers — so an incoming visitor message or attachment shows without a refresh.
        try:
            from fullfinity.engine.websocket import notify_record_message

            await notify_record_message("HelpdeskTicket", self.id, message.id)
        except Exception:
            pass

        # Reopen if closed within the configurable window.
        if self.stage and self.stage.is_close and self.closed_at:
            CompanyConfig = get_model("CompanyConfig")
            window_days = await CompanyConfig.get_value(
                "helpdesk_reopen_window_days", self.company_id, default=7
            )
            if window_days and datetime.now() <= self.closed_at + timedelta(days=window_days):
                await self.action_reopen()

    # ------------------------------------------------------------ email (outbound)
    async def _customer_email(self):
        """Best email to reach the reporter on: the denormalised field, else the
        linked contact's email."""
        if self.email:
            return self.email
        await self.fetch_related("contact")
        if self.contact and self.contact.email:
            return self.contact.email
        return None

    async def _send_customer_email(self, subject, body, author=None):
        """Post a public chatter message on the ticket AND queue it as an email to
        the customer. The message carries a tracking identifier, so the customer's
        reply threads back onto this ticket. Returns the message, or None if there
        is no address to reach."""
        recipient = await self._customer_email()
        if not recipient:
            return None

        author_contact = None
        if author is not None:
            await author.fetch_related("contact")
            author_contact = author.contact

        # A stable tracking id so the customer's reply threads back onto this ticket
        # (the customer's mail client echoes it in In-Reply-To/References).
        env = env_ctx.get()
        tracking_identifier = f"{env.db_name}_{uuid.uuid4()}@fullfinity" if env else None

        Message = get_model("Message")
        message = await Message.create(
            content=body,
            name=subject,
            author=author_contact.id if author_contact else None,
            message_type="Message",
            read=False,
            model="HelpdeskTicket",
            document=self.id,
            tracking_identifier=tracking_identifier,
        )

        await get_model("EmailMessage").queue_email(
            author=author,
            contact_emails=[recipient],
            subject=subject,
            body=body,
            message=message,
            company=self.company_id,
        )
        return message

    async def post_reply(self, body, author=None):
        """An agent's public reply: threaded onto the ticket and emailed to the
        customer. (First-response SLA marking is added by the helpdesk_sla extension.)"""
        message = await self._send_customer_email(subject=f"Re: {self.name}", body=body, author=author)
        return message

    async def _maybe_acknowledge(self):
        """On an email-channel ticket, send the auto-acknowledgement (if enabled)."""
        if self.channel != "Email":
            return
        CompanyConfig = get_model("CompanyConfig")
        # Default True until an admin saves the setting (get_value returns its
        # `default` when nothing is stored — it doesn't read the field's default).
        enabled = await CompanyConfig.get_value(
            "helpdesk_auto_acknowledge", self.company_id, default=True
        )
        if not enabled:
            return
        await self._send_customer_email(
            subject=f"Re: {self.name}",
            body=(
                "Thanks for contacting support — we've received your request and "
                "logged it as a ticket. We'll get back to you shortly."
            ),
        )


class FkHelpdeskTicketTag(Model):
    ticket = ManyToOne(
        "HelpdeskTicket",
        related_name="ticket_tags",
        index=True,
        on_delete="CASCADE",
    )
    tag = ManyToOne(
        "HelpdeskTag",
        related_name="tag_tickets",
        index=True,
        on_delete="CASCADE",
    )
