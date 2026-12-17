# SPDX-License-Identifier: Apache-2.0
import html
import uuid
from datetime import datetime, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


# Least to most urgent — the order is meaningful (a merge keeps the most urgent).
TICKET_PRIORITIES = ["Low", "Medium", "High", "Urgent"]


class HelpdeskTicketType(Model):
    """Configurable ticket type (Question, Incident, …). A model, not a hard-coded
    Selection, so installs can add their own (per the Selection-vs-code rule)."""

    _verbose_name = "Helpdesk Ticket Type"
    name = Char(max_length=100, required=True, description="Name", translate=True)


class HelpdeskTag(Model):
    _verbose_name = "Helpdesk Tag"
    name = Char(max_length=50, required=True, description="Name")
    color = Char(max_length=7, description="Tag Color", hint="A swatch from the tag palette.")


class HelpdeskTicket(Model):
    """A support ticket. Structurally a CRM lead with a built-in conversation: it
    opts into the generic collaboration (`_collaborate`) and field-change tracking
    (`_track`); the customer thread, followers and notifications come for free."""

    _verbose_name = "Helpdesk Ticket"
    _global_search = True
    _collaborate = True
    _track = True
    # The assigned agent and the customer follow the ticket — so every future message
    # lands in the right badge / unread inbox / feed. The framework subscribes them on
    # create and on every reassignment (idempotent, additive); no hand-rolled wiring.
    _follow_fields = ["assigned_user", "contact"]
    _order_by = ["sequence ASC", "id DESC"]

    # Where the card sits in its lane. The board writes it on drop (the resequence
    # endpoint renumbers the lane 1..N in the order it shows), so a dropped card stays where
    # it was put instead of snapping back to creation order on the next read. A new record's
    # 0 sorts above every placed one: what was just created is at the top until someone
    # moves it. Not tracked: a drop renumbers every card below it, and twenty "Position
    # changed" lines in twenty change logs would record one gesture as twenty events.
    sequence = Integer(default=0, description="Position", readonly=True, track=False)
    name = Char(max_length=255, required=True, index=True, description="Subject")
    description = Text(description="Description")
    active = Boolean(default=True)

    contact = ManyToOne(
        "Contact",
        related_name="helpdesk_tickets",
        description="Customer",
        on_delete="SET NULL",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
        searchable=True,
    )
    email = Char(max_length=255, description="Email", searchable=True)
    phone = Char(max_length=50, phone=True, description="Phone")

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
        filter="Q(groups__identifier='core_internal')",
    )
    stage = ManyToOne(
        "HelpdeskStage",
        related_name="tickets",
        description="Stage",
        on_delete="RESTRICT",
        default=lambda self: self._default_stage(),
    )

    priority = Selection(
        choices=TICKET_PRIORITIES,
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
        required=True,
    )

    closed_at = Datetime(description="Closed At")
    merged_into = ManyToOne(
        "HelpdeskTicket",
        related_name="merged_tickets",
        description="Merged Into",
        on_delete="SET NULL",
    )

    # ------------------------------------------------------------------ lifecycle
    async def _default_stage(self):
        """First pipeline stage — resolved at form-open so a new ticket shows its stage
        immediately rather than blank-until-save. The RECORD, not its id: a relational
        default hydrates the new-record form, and an id arrives there as a nameless stub."""
        return await get_model("HelpdeskStage").filter().order_by("sequence ASC").first()

    async def portal_raise_refusal(cls, contact):
        """Why `contact` may not raise a ticket from the portal, or None when they may.

        None here: every portal customer may ask for help. A module that restricts support —
        to customers with a running support contract, say — extends this, returns the reason
        in the customer's own terms ("Support is included with …"), and calls `super()` first
        so two such rules both apply. The portal shows the reason where its "New Ticket"
        button would be, and the new-ticket routes refuse with it, so there is no second
        answer to keep in step. Tickets the customer already has stay readable either way.
        """
        return None

    async def create(cls, records):
        """Route the ticket to an assignee after creation. (The pipeline stage is a
        form-open field default — see `_default_stage` — not set here.)

        A ticket raised straight into a closing stage (an import of past tickets, a
        phone call answered on the spot) is closed from the moment it exists, so it gets
        its `closed_at` here exactly as `update()` stamps one on the way in — otherwise it
        never counts as solved, and the reopen window has nothing to measure from. A
        default: a `closed_at` the caller supplied is kept."""
        Stage = get_model("HelpdeskStage")
        for record in records:
            stage = record.get("stage")
            if not stage or record.get("closed_at"):
                continue
            if not isinstance(stage, Model):
                stage = await Stage.filter(id=stage).first()
            if stage is not None and stage.is_close:
                record["closed_at"] = utc_now()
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
                vals["closed_at"] = utc_now() if is_close else None

        return await super().update(records, **vals)

    # ------------------------------------------------------------------- actions
    async def _auto_assign(self):
        """Assign via the team's policy if the ticket has no assignee yet.

        Manual is a legitimate policy for a queue someone triages later — but not for live chat,
        where a person is watching a spinner. Manual there leaves the ticket unowned, and since
        followers come from `assigned_user`, nobody is notified at all: the chat arrives in
        silence. So a Chat ticket on a Manual team falls back to Round-Robin, giving it exactly
        one owner who then gets the notification. Every other policy is honoured as configured.
        """
        if self.assigned_user:
            return
        await self.fetch_related("team")
        if not self.team:
            return
        is_chat = self.channel == "Chat"
        override = "Round-Robin" if (is_chat and (self.team.assignment_method or "Manual") == "Manual") else None
        # Chat routes to someone actually connected; an email queue doesn't care who's at their
        # desk right now, so presence only gates the real-time channel.
        assignee = await self.team.next_assignee(method=override, require_online=is_chat)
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
        """Move a CLOSED ticket back into the pipeline. A no-op on an open one.

        The guard is not belt-and-braces: the portal exposes this in `allowed_actions`, and
        that allowlist is all the POST route checks — a button's `visible:` gate decides
        what is DRAWN, and only the signature flow re-evaluates it server-side. So without
        this, a hand-posted reopen on a ticket already in "In Progress" would drag it back
        to the first open stage and silently undo an agent's triage. Reopening something
        that is already open has no meaning, so answering "nothing to do" is both the safe
        and the correct reading — an error would be wrong for a caller reopening a batch.
        """
        await self.fetch_related("stage")
        if self.stage and not self.stage.is_close:
            return

        Stage = get_model("HelpdeskStage")
        open_stage = await Stage.filter(is_close=False).order_by("sequence ASC").first()
        if not open_stage:
            raise UserError("No open stage is configured.")
        await self.update(stage=open_stage)

    async def action_merge(cls, records):
        """The Merge button: open the merge wizard on the selected tickets.

        Declared over the selection, so a list click with five rows ticked opens ONE wizard
        holding all five; from a ticket's own form it opens with that one ticket, and the
        agent adds its duplicates in the wizard."""
        return {
            "type": "wizard",
            "model": "HelpdeskTicketMergeWizard",
            "title": t("Merge Tickets"),
            "ctx": {
                "active_model": "HelpdeskTicket",
                "active_ids": [ticket.id for ticket in records],
            },
        }

    # ---------------------------------------------------------------------- merge
    # ONE merge implementation: `merge_tickets` on the ticket that survives. The flow is
    # fixed here; what moves is extended through three seams an add-on overrides (calling
    # super()) instead of the base knowing which add-ons exist:
    #
    #   _merge_check(others)     refuse a merge the add-on cannot honour (raise UserError)
    #   _merge_values(others)    vals written onto the surviving ticket (blanks it adopts)
    #   _merge_transfer(others)  move the add-on's rows from `others` onto this ticket
    #
    # `_merge_transfer` runs elevated: the rows it moves belong to whoever wrote them (a
    # colleague's message, an activity only its assignee may edit, someone else's
    # timesheet), and merging is a decision about the TICKET. The ticket writes themselves —
    # the surviving ticket's new values and the archiving of the others — run as the user
    # first, so somebody who cannot edit every ticket involved is refused before anything
    # has moved.

    async def merge_tickets(self, others):
        """Merge `others` into this ticket and archive them. Returns a `notify` result.

        Everything that belongs to the other tickets lands here — the conversation (messages
        and notes, which carry their email threading with them, so a customer replying to an
        old email reaches this ticket), files, followers, activities, portal links, tags,
        and whatever each add-on contributes. Each merged ticket keeps its own change log,
        is archived with `merged_into` pointing here, and gets a note saying so; this ticket
        gets a note naming what was merged, plus each merged ticket's description.
        """
        Ticket = get_model("HelpdeskTicket")
        other_ids = list(dict.fromkeys(o.id for o in others if o.id and o.id != self.id))
        if not other_ids:
            raise UserError(t("Select at least two tickets to merge."))
        # Re-read: the caller may hand over wizard stubs, and an archived ticket must be
        # found (to be refused below if it was merged already), not silently dropped.
        others = await Ticket.filter(id__in=other_ids).include_archived().all()
        if len(others) != len(other_ids):
            raise UserError(t("Some of these tickets no longer exist or are not available to you."))

        await self._merge_check(others)

        vals = await self._merge_values(others)
        if vals:
            await self.update(**vals)
        await Ticket.update(others, merged_into=self.id, active=False)

        with elevate():
            await self._merge_transfer(others)
        await self._merge_post_notes(others)

        return {
            "type": "notify",
            "color": "green",
            "message": t_plural(
                "Merged {count} ticket into “{ticket}”.",
                "Merged {count} tickets into “{ticket}”.",
                count=len(others),
                ticket=self.name,
            ),
        }

    async def _merge_check(self, others):
        """Refuse a merge that would lose or expose something. Add-ons extend it."""
        tickets = [self, *others]
        for ticket in others:
            if ticket.merged_into_id:
                raise UserError(
                    t("“{ticket}” was already merged into another ticket.", ticket=ticket.name)
                )
        if len({ticket.company_id for ticket in tickets}) > 1:
            raise UserError(
                t("These tickets belong to different companies, and a ticket can only be merged with tickets of its own company.")
            )
        # One customer. The merged conversation is shown to the surviving ticket's customer
        # (portal, emails, followers), so merging two customers' tickets would hand one of
        # them the other's messages. A ticket with no customer is anyone's duplicate; one
        # with only an email address is compared by address.
        identities = [await ticket._merge_customer_identity() for ticket in tickets]
        contacts = {contact_id for contact_id, _ in identities if contact_id}
        if len(contacts) > 1:
            raise UserError(
                t("These tickets are from different customers. Only tickets from the same customer can be merged, because the merged conversation is shown to that customer.")
            )
        # Two tickets on the same contact are the same customer whatever address each was
        # written from; the address only decides it when one side has no contact.
        for i, (contact_a, email_a) in enumerate(identities):
            for contact_b, email_b in identities[i + 1:]:
                if contact_a and contact_b:
                    continue
                if email_a and email_b and email_a != email_b:
                    raise UserError(
                        t("These tickets are from different email addresses. Only tickets from the same customer can be merged, because the merged conversation is shown to that customer.")
                    )

    async def _merge_customer_identity(self):
        """(contact id, lower-cased email) — who this ticket's conversation is with."""
        await self.fetch_related("contact")
        email = self.email or (self.contact.email if self.contact else None)
        return self.contact_id, (email or "").strip().lower() or None

    async def _merge_values(self, others):
        """What the surviving ticket adopts: the blanks it can fill from the merged ones
        (first ticket that has a value wins), every tag, and the most urgent priority — a
        duplicate raised as Urgent does not become Low by being merged."""
        vals = {}
        if not self.contact_id:
            contact = next((o.contact_id for o in others if o.contact_id), None)
            if contact:
                vals["contact"] = contact
        if not self.ticket_type_id:
            ticket_type = next((o.ticket_type_id for o in others if o.ticket_type_id), None)
            if ticket_type:
                vals["ticket_type"] = ticket_type
        if not self.assigned_user_id:
            assignee = next((o.assigned_user_id for o in others if o.assigned_user_id), None)
            if assignee:
                vals["assigned_user"] = assignee
        if not self.email:
            email = next((o.email for o in others if o.email), None)
            if email:
                vals["email"] = email
        if not self.phone:
            phone = next((o.phone for o in others if o.phone), None)
            if phone:
                vals["phone"] = phone

        most_urgent = max(
            (ticket.priority for ticket in [self, *others] if ticket.priority in TICKET_PRIORITIES),
            key=TICKET_PRIORITIES.index,
            default=self.priority,
        )
        if most_urgent != self.priority:
            vals["priority"] = most_urgent

        await self.fetch_related("tags")
        own_tags = {tag.id for tag in (self.tags or [])}
        new_tags = []
        for other in others:
            await other.fetch_related("tags")
            for tag in other.tags or []:
                if tag.id not in own_tags:
                    own_tags.add(tag.id)
                    new_tags.append(tag.id)
        if new_tags:
            vals["tags"] = [["link", new_tags]]
        return vals

    async def _merge_transfer(self, others):
        """Move what belongs to `others` onto this ticket (runs elevated — see above).

        - Messages and notes move; **tracking entries stay**: they are the merged ticket's
          own change log ("Stage: New → In Progress" happened to IT), and on this ticket
          they would describe changes it never had.
        - Files move, except a file held by one of the ticket's own file fields — that is
          the field's value on the merged ticket, not something filed against it.
        - Activities, portal links (a customer following an old link lands here), and
          tickets that had been merged into one of these earlier all move.
        - Followers are added; nobody following this ticket is removed.
        """
        ids = [other.id for other in others]
        model = "HelpdeskTicket"
        await get_model("Message").filter(
            Q(model=model) & Q(document__in=ids) & Q(message_type__neq="Tracking")
        ).update(document=self.id)
        await get_model("Attachment").filter(
            Q(model=model) & Q(record__in=ids) & (Q(field__isnull=True) | Q(field=""))
        ).update(record=self.id)
        await get_model("Activity").filter(model=model, record__in=ids).update(record=self.id)
        await get_model("PortalAccess").filter(model=model, record_id__in=ids).update(record_id=self.id)
        await get_model("HelpdeskTicket").filter(merged_into__in=ids).include_archived().update(
            merged_into=self.id
        )

        await self.fetch_related("followers")
        following = {contact.id for contact in (self.followers or [])}
        joining = []
        for other in others:
            await other.fetch_related("followers")
            for contact in other.followers or []:
                if contact.id not in following:
                    following.add(contact.id)
                    joining.append(contact.id)
        if joining:
            await self.update(followers=[["link", joining]])

    async def _merge_post_notes(self, others):
        """A note on each merged ticket pointing here, and on this one naming them — plus
        each merged ticket's description, which is part of the request and lives in a field
        the merge does not otherwise carry. Bounded: the summary names a few and counts the
        rest; the per-ticket detail is one note each."""
        env = env_ctx.get()
        author = env.user.contact_id if env and env.user else None
        Message = get_model("Message")
        notes = []
        for other in others:
            notes.append({
                "content": html.escape(t("Merged into “{ticket}”.", ticket=self.name)),
                "author": author,
                "message_type": "Note",
                "model": "HelpdeskTicket",
                "document": other.id,
            })
        notes.append({
            "content": html.escape(t_plural(
                "Merged {count} ticket into this one: {tickets}.",
                "Merged {count} tickets into this one: {tickets}.",
                count=len(others),
                tickets=summarize_list([other.name for other in others]),
            )),
            "author": author,
            "message_type": "Note",
            "model": "HelpdeskTicket",
            "document": self.id,
        })
        for other in others:
            description = (other.description or "").strip()
            if not description:
                continue
            notes.append({
                "name": t("Description of “{ticket}”", ticket=other.name),
                "content": html.escape(description).replace("\n", "<br>"),
                "author": author,
                "message_type": "Note",
                "model": "HelpdeskTicket",
                "document": self.id,
            })
        await Message.create(notes)

    # -------------------------------------------------- customer reply (any channel)
    async def register_customer_reply(self, message):
        """Called when a *customer* posts a public reply onto this ticket (portal or
        inbound email). Live-appends to anyone viewing it and reopens the ticket if it was
        closed within the reopen window. One seam, every inbound channel.

        The follower notification (badge / unread inbox / WS toast) is NOT raised here — the
        bare-create reply site (`notify_record_followers`) owns it, so the assignee (an
        auto-followed follower) is pinged exactly once regardless of channel."""
        await self.fetch_related("stage")

        # (The live-append to anyone viewing this ticket is raised by `Message.create`
        # itself, for every channel, so there is nothing to do here.)

        # Reopen if closed within the configurable window.
        if self.stage and self.stage.is_close and self.closed_at:
            CompanyConfig = get_model("CompanyConfig")
            window_days = await CompanyConfig.get_value(
                "helpdesk_reopen_window_days", self.company_id, default=7
            )
            if window_days and utc_now() <= self.closed_at + timedelta(days=window_days):
                await self.action_reopen()

    async def register_agent_reply(self, agent):
        """Called when a STAFF member posts a public reply onto this ticket — from the
        message panel, or through `post_reply`. One seam for every way an agent answers, so
        whatever an answer means (the agent follows the ticket and claims it when nobody
        owns it here; a first-response target is met in the SLA add-on) happens however the
        answer was written."""
        await agent.fetch_related("contact")
        await self.fetch_related("followers")
        if agent.contact_id and agent.contact_id not in {c.id for c in (self.followers or [])}:
            await self.update(followers=[["link", agent.contact_id]])
        if not self.assigned_user_id:
            await self.update(assigned_user=agent)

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
        """Post a public collaboration message on the ticket AND queue it as an email to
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
            model="HelpdeskTicket",
            document=self.id,
            tracking_identifier=tracking_identifier,
        )

        await get_model("Message").queue_email(
            author=author,
            contact_emails=[recipient],
            subject=subject,
            body=body,
            # An agent answering a customer: a person writing, so it reads like one.
            layout="Personal",
            message=message,
            company=self.company_id,
        )

        # Route the outbound reply into the follower inbox so the rest of the team sees a
        # reply went out (the author is excluded; the customer gets the email, not a ping).
        try:
            await message.notify_record_followers()
        except Exception:
            pass

        return message

    async def post_reply(self, body, author=None):
        """An agent's public reply: threaded onto the ticket and emailed to the
        customer. The message it posts goes through `register_agent_reply` like any other
        staff reply, which is where answering a ticket takes effect."""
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
            body=t(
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
