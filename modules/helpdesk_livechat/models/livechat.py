# SPDX-License-Identifier: Apache-2.0
"""Live chat — a website visitor conversation that IS a helpdesk ticket.

Net-new vs internal chat is only the two things internal chat doesn't need: an anonymous
**visitor identity** (a per-session token instead of a user cookie) and an **embeddable
widget** (served by the routes). Everything else is reused: routing is the team's helpdesk
assignment, the transcript is ordinary `Message`s on the backing `HelpdeskTicket`, and the
agent is notified through the Task B real-time rails (`register_customer_reply`).
"""

import logging
import secrets
import re
import html as _htmllib
from datetime import datetime, timedelta, timezone

from fullfinity.engine.base import *
from fullfinity.engine.valkey import get_async_valkey

_logger = logging.getLogger(__name__)

# The window a session falls back to when its widget was deleted out from under it.
_DEFAULT_IDLE_MINUTES = 30

# How long a reply written to a visitor who has left waits before the chat ends and the
# transcript carries it to them. Long enough for an agent's follow-up lines ("Found it." /
# "Here's the link.") to travel in the same email; short enough that the answer is prompt.
_REPLY_GRACE_MINUTES = 2


def _waiting_on_the_team(last_message, visitor_contact_id):
    """True while the visitor has the last word — their question is unanswered, so the chat
    must stay open (and in the agents' queue) however long it has been quiet. A chat with no
    messages at all is waiting on nobody."""
    return last_message is not None and last_message.author_id == visitor_contact_id


def _naive_utc(value):
    """Datetime columns come back naive UTC (the field converts on write). A value that
    arrives aware — a freshly-assigned `datetime.now(timezone.utc)` — is put in the same
    frame so the two are comparable at all."""
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _html_to_text(value):
    """The collaboration stores rich-text HTML; the visitor widget shows plain text, so turn block
    tags into newlines, strip the rest, and decode entities (no '<p>test</p>' in the bubble)."""
    if not value:
        return ""
    text = re.sub(r"(?i)<br\s*/?>", "\n", value)
    text = re.sub(r"(?i)</p\s*>|</div\s*>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return _htmllib.unescape(text).strip()


def _text_to_html(value):
    """The inverse: plain text the visitor typed → the rich-text HTML the ticket stores.

    The widget's composer is a textarea, so a message legitimately carries newlines — and the
    agent reads it through the collaboration, which renders `content` as HTML. Stored raw, every
    line break collapsed into one run-on paragraph on the agent's screen while the widget (which
    escapes into a `pre-wrap` bubble) showed them correctly, so nothing looked broken from the
    visitor's side. Escaping is the same requirement from the other direction: a visitor writing
    "a < b" must reach the agent as text, not as the start of a tag the sanitizer then eats.
    `_html_to_text` reverses both, so the transcript the widget renders is what was typed."""
    if not value:
        return ""
    return _htmllib.escape(value, quote=False).replace("\n", "<br>")

# Presence is EPHEMERAL — held in Valkey TTL keys, NOT written to Postgres on the (frequent)
# poll. A visitor poll fires every ~3s per open widget; doing a row UPDATE each time (WAL +
# bloat + the record-change hook) is the dominant cost at scale. The TTL window doubles as the
# "online" definition; the key simply lapses when the visitor stops polling.
# The online TTL must outlast the visitor's poll interval. A FOREGROUND widget polls ~every 3s,
# but a BACKGROUNDED browser tab is throttled to ~60s — so a 20s window made an open-but-
# Presence rides the visitor's live WebSocket: touch_seen on connect + each WS heartbeat (~25s),
# and clear_presence on disconnect. The TTL is just a backstop if a disconnect is missed.
_ONLINE_WINDOW = 40  # seconds the seen-key lives → counts as online (> the ~25s WS heartbeat)
_TYPING_WINDOW = 6   # seconds the typing-key lives → shows "typing…"
_PRESENCE_VALKEY = "websockets_valkey"


_LIVE_ATTACHMENT_TTL = 86400          # a day — the panel the visitor has open right now
_EMAIL_ATTACHMENT_TTL = 30 * 86400    # a month — a transcript sitting in their inbox


def _signed_view_url(attachment_id, ttl=_LIVE_ATTACHMENT_TTL):
    """A relative, HMAC-signed /filestore view URL the cookieless widget can load cross-origin
    (the visitor has no session). The widget prepends our origin."""
    from fullfinity.engine.utils import build_file_url

    return build_file_url(attachment_id, ttl=ttl, relative=True)


def _serialize_message(m, visitor_contact_id, attachment_ttl=_LIVE_ATTACHMENT_TTL):
    """One public message in the visitor widget's shape (id/body/author/is_agent/attachments).
    Shared by the initial transcript and the live WS push so both render identically.

    `attachment_ttl` is how long the signed file links stay good. The panel's default is a day
    because the panel is open now; an emailed transcript needs links that outlive the reader's
    inbox habits, and a day-old signature is a dead link in a mail opened on Monday."""
    attachments = [
        {
            "id": a.id,
            "name": a.name,
            "mimetype": a.mimetype,
            "url": _signed_view_url(a.id, ttl=attachment_ttl),
            "is_image": (a.mimetype or "").startswith("image/"),
        }
        for a in (m.attachments or [])
    ]
    return {
        "id": m.id,
        "body": _html_to_text(m.content),
        "author_name": m.author.name if m.author else "Support",
        # The widget's avatar letters, by the one rule every surface uses — the widget's
        # own script had a copy that turned "Amir (Acme Tools)" into "A(".
        "author_initials": initials_of(m.author.name if m.author else "Support", "S"),
        "is_agent": (m.author_id != visitor_contact_id),
        "attachments": attachments,
    }




class LiveChatChannel(Model):
    """Configuration for one embeddable chat widget: which team fields it and what the
    visitor sees. (A 'channel' in the website-widget sense, not a chat Channel.)"""

    _verbose_name = "Live Chat Widget"

    name = Char(max_length=255, required=True, description="Name")
    team = ManyToOne(
        "HelpdeskTeam",
        related_name="livechat_channels",
        required=True,
        on_delete="RESTRICT",
        description="Support Team",
        hint="Visitor chats become tickets routed to this team.",
    )
    welcome_message = Text(
        default="Hi there! 👋 How can we help you today?",
        description="Welcome Message",
    )
    offline_message = Text(
        default="Nobody's available to chat right now — leave your message and we'll email you a reply.",
        description="Offline Message",
        hint="Shown to a visitor who starts a chat when no agent on the team is online.",
    )
    button_text = Char(max_length=100, default="Chat with us", description="Button Text")
    color = Char(
        max_length=20,
        description="Accent Color",
        hint="Leave blank and the widget wears your website theme's own accent — on an external "
        "site it falls back to near-black. Set a hex colour to override it; the text on top "
        "auto-contrasts either way.",
    )
    idle_timeout_minutes = Integer(
        default=30,
        description="End Chat After",
        hint="Minutes of silence after the visitor has gone before the conversation is ended "
        "and the transcript emailed to them. 0 never ends a chat automatically.",
    )
    active = Boolean(default=True, description="Active")
    # Show this widget on the Fullfinity website automatically (the base web template loads
    # /livechat/auto.js, which serves the first published widget). Toggle off to take it down.
    published = Boolean(default=True, description="Show on Website")
    # System record (the shipped default widget) — protected from deletion; archive/unpublish
    # instead. Set True only by the data seed.
    is_system = Boolean(default=False, description="System Record")
    embed_code = Char(
        max_length=400,
        calculate="calc_embed_code",
        description="Embed Code",
        hint="Paste on any external site. Optionally add data-name and data-email (or set "
        "window.__FLC_VISITOR__) to skip the pre-chat form for visitors the site already knows.",
    )

    @Model.calculate("id", "color")
    async def calc_embed_code(self):
        """The <script> snippet to drop on any external site (WordPress, etc.). The website
        itself is handled automatically via /livechat/auto.js, so this is for embedding
        elsewhere. data-db carries the tenant DB so the widget's cookieless cross-origin
        fetches resolve the right database.

        data-color is emitted only when an accent was actually chosen — an external page has
        no theme variables to inherit, so an unset widget lets the script's own fallback
        stand rather than baking today's default into a snippet somebody pastes once."""
        base = await get_base_url() or "https://YOUR-DOMAIN"
        db = env_ctx.get().db_name
        for record in self:
            if not record.id:
                record.embed_code = ""
                continue
            color = f' data-color="{record.color}"' if record.color else ""
            record.embed_code = (
                f'<script src="{base}/livechat/widget.js" '
                f'data-channel="{record.id}" data-db="{db}"{color} async></script>'
            )


    async def has_online_agent(self):
        """Is anyone on this widget's team actually at their desk?

        A visitor typing into a widget nobody is watching is the worst version of live chat —
        it looks synchronous and behaves like a void. The widget says so up front instead, which
        is only honest now that an email address is mandatory: the reply always has somewhere to
        land, so "we'll email you" is a promise we can keep.
        """
        from fullfinity.engine.websocket import is_online

        await self.fetch_related("team")
        if not self.team:
            return False
        await self.team.fetch_related("members")
        db_name = env_ctx.get().db_name
        for member in self.team.members or []:
            if await is_online(member.id, db_name):
                return True
        return False


class LiveChatSession(Model):
    """One visitor conversation. Backed by a `HelpdeskTicket` (channel='Chat'); the
    transcript is `Message`s on that ticket. The `token` is the visitor's bearer for their
    OWN session only — it never grants access to anything else."""

    _verbose_name = "Live Chat Session"
    # Nothing locks: Active/Closed is the conversation's live status, written by the system
    # (an idle sweep, an agent solving the ticket) — a session can be closed more than once and
    # is stamped with its transcript afterwards. The transcript lives on the ticket.
    _controlled_edits = []
    _name_field = "visitor_name"
    _order_by = ["created_date DESC"]

    token = Char(max_length=80, required=True, index=True, description="Session Token")
    livechat_channel = ManyToOne(
        "LiveChatChannel",
        related_name="sessions",
        on_delete="SET NULL",
        description="Widget",
    )
    ticket = ManyToOne(
        "HelpdeskTicket",
        related_name="livechat_sessions",
        on_delete="CASCADE",
        description="Ticket",
    )
    # A session is created from its widget channel (before any ticket exists), so derive
    # the company from the channel's team — the reliable path for pre-ticket visitor chats.
    company = ManyToOne(
        "Company",
        related_name="livechat_sessions",
        description="Company",
        related_field="livechat_channel__team__company",
        on_delete="CASCADE",
    )
    visitor_name = Char(max_length=255, description="Visitor Name")
    visitor_email = Char(max_length=255, description="Visitor Email")
    status = Selection(
        choices=["Active", "Closed"],
        default="Active",
        max_length=20,
        description="Status",
    )
    # Live presence lives in Valkey (see touch_seen/mark_typing) — NOT written here per poll.
    # last_seen is persisted only on close() as a record of when the visitor was last active.
    last_seen = Datetime(description="Visitor Last Seen")
    # Stamped when the visitor has been emailed their copy of the conversation. It is the
    # idempotence key, not a report: a session can be closed more than once (an idle sweep and
    # an agent solving the ticket race each other), and a second transcript is a second email
    # about a conversation that already ended.
    transcript_sent_at = Datetime(description="Transcript Sent")

    def _presence_keys(self):
        db = env_ctx.get().db_name
        return f"lc:seen:{db}:{self.id}", f"lc:typing:{db}:{self.id}"

    async def touch_seen(self):
        """The poll's heartbeat — a Valkey TTL key, not a DB write (called every ~3s/widget)."""
        seen, _ = self._presence_keys()
        await get_async_valkey(_PRESENCE_VALKEY).set(seen, "1", ex=_ONLINE_WINDOW)

    async def mark_typing(self):
        seen, typing = self._presence_keys()
        aws = get_async_valkey(_PRESENCE_VALKEY)
        await aws.set(typing, "1", ex=_TYPING_WINDOW)
        await aws.set(seen, "1", ex=_ONLINE_WINDOW)

    async def is_online(self):
        if self.status != "Active":
            return False
        seen, _ = self._presence_keys()
        return bool(await get_async_valkey(_PRESENCE_VALKEY).exists(seen))

    async def is_typing(self):
        if self.status != "Active":
            return False
        _, typing = self._presence_keys()
        return bool(await get_async_valkey(_PRESENCE_VALKEY).exists(typing))

    # ------------------------------------------------------------------ lifecycle
    async def start(cls, livechat_channel, visitor_name=None, visitor_email=None):
        """Anonymous visitor: open a fresh Chat ticket + session on an UNVERIFIED contact.

        The email is whatever they typed, so it identifies nobody. The chat is never attached to
        an existing contact with that address — that let a stranger author messages as the real
        customer, inside that customer's own history, and have the transcript mailed to them.
        It goes on a contact flagged `livechat_unverified`: the one an earlier anonymous chat
        made for this address, else a new one. See resume_or_start_for_contact for the
        logged-in path, where identity is real.

        Name AND email are required. Without an address the conversation is unreachable the moment
        the visitor closes the tab (the live push dies with the session and the email fallback has
        no recipient), and every anonymous start would mint another undedupable contact."""
        name = (visitor_name or "").strip()
        email = (visitor_email or "").strip()
        if not name:
            raise UserError("Please enter your name to start a chat.")
        if not email:
            raise UserError("Please enter your email so we can reply to you.")
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            raise UserError("That email address looks incomplete.")

        Contact = get_model("Contact")
        contact = await Contact.filter(
            email__iexact=email, livechat_unverified=True
        ).order_by("id ASC").first()
        if not contact:
            contact = (await Contact.create(name=name, email=email, livechat_unverified=True))[0]
        return await cls._open(livechat_channel, contact, name, email)

    async def resume_for_contact(cls, livechat_channel, contact):
        """The visitor's most recent still-open chat on this widget, or None. Identity-keyed
        (not a per-browser token), so it follows them across devices/browsers. Resume-only —
        never creates, so a logged-in pageview doesn't spawn a ticket."""
        return (
            await cls.filter(livechat_channel=livechat_channel.id, status="Active")
            .filter(ticket__contact=contact.id)
            .order_by("created_date DESC")
            .first()
        )

    async def resume_or_start_for_contact(cls, livechat_channel, contact):
        """Logged-in visitor (known identity): resume their open chat if one exists, else open a
        fresh one for their Contact. Called on real engagement ('Start chat'), not on pageview."""
        existing = await cls.resume_for_contact(livechat_channel, contact)
        if existing:
            return existing
        return await cls._open(livechat_channel, contact, contact.name, contact.email)

    async def _open(cls, livechat_channel, contact, visitor_name, visitor_email):
        """Create the backing Chat-channel ticket (routed to the widget's team) + a session token
        for `contact`. Shared by the anonymous and logged-in entry points."""
        await livechat_channel.fetch_related("team")
        team = livechat_channel.team
        if not team:
            raise UserError("This chat widget has no support team configured.")

        ticket = (await get_model("HelpdeskTicket").create(
            name=f"Live chat with {visitor_name or (contact.name if contact else None) or 'a visitor'}",
            contact=contact,
            email=visitor_email,
            team=team,
            channel="Chat",
            company=team.company_id,
        ))[0]

        return (await cls.create(
            token=secrets.token_urlsafe(32),
            livechat_channel=livechat_channel,
            ticket=ticket,
            visitor_name=visitor_name,
            visitor_email=visitor_email,
            status="Active",
        ))[0]

    async def visitor_contact(self):
        await self.fetch_related("ticket")
        await self.ticket.fetch_related("contact")
        return self.ticket.contact

    async def post_visitor_message(self, body):
        """A visitor message (PLAIN text, newlines and all) → a public `Message` authored by the
        visitor contact, stored as the HTML the collaboration renders. Routed
        through `notify_record_followers` so the ticket's followers (incl. the auto-followed
        assignee) get it in their badge / unread inbox / WS toast."""
        contact = await self.visitor_contact()
        await self.touch_seen()
        message = (await get_model("Message").create(
            content=_text_to_html(body),
            author=contact,
            from_email=self.visitor_email or (contact.email if contact else None),
            message_type="Message",
            model="HelpdeskTicket",
            document=self.ticket_id,
        ))[0]
        await message.notify_record_followers()
        return message

    async def post_visitor_attachment(self, filename, content_base64):
        """A visitor file upload → an Attachment on the ticket + a public Message linking it, so it
        threads into the agent's collaboration (which renders message attachments) and the transcript.
        Same author/notify path as a text message — followers get it via notify_record_followers."""
        contact = await self.visitor_contact()
        await self.touch_seen()
        att_id = await get_model("Attachment").create_from_file(
            content_base64, filename, model="HelpdeskTicket", record=self.ticket_id
        )
        # The file is linked IN the create, not after it: creating a Message is what pushes it
        # to the visitor's widget, so a message linked a moment later reaches them with no body
        # and no attachment — an empty bubble, which renders as a featureless blob of accent
        # colour in their own conversation. One write, one complete message.
        msg = (await get_model("Message").create(
            content="",
            name=filename,
            author=contact,
            from_email=self.visitor_email or (contact.email if contact else None),
            message_type="Message",
            model="HelpdeskTicket",
            document=self.ticket_id,
            attachments=[["link", att_id]],
        ))[0]
        await msg.notify_record_followers()
        return msg

    async def post_agent_reply(self, body, author):
        """An agent reply (PLAIN text) → a public `Message`. `author` is the agent User. This is
        the API path, so the body is escaped like a visitor's; it goes through the same
        `create_message` as a reply typed in the chat thread, so how it reaches the visitor
        (live, or by the transcript once they have left) is decided in one place —
        `MessageLivechat.create_message`."""
        author_contact = None
        if author is not None:
            await author.fetch_related("contact")
            author_contact = author.contact
        return await get_model("Message").create_message(
            body=_text_to_html(body),
            subject="",
            author=author_contact,
            message_type="Message",
            model="HelpdeskTicket",
            document=self.ticket_id,
            contacts=[],
            attachments=[],
        )

    async def latest_public_message(self):
        """The newest message the visitor can see (never a Note or Tracking), or None."""
        return await (
            get_model("Message")
            .filter(model="HelpdeskTicket", document=self.ticket_id, message_type="Message")
            .order_by("id DESC")
            .first()
        )

    async def deliver_reply_to_absent_visitor(self, message):
        """An agent answered a visitor who is no longer at the widget: the reply cannot reach
        them live, so the chat ends shortly and its transcript — which includes the reply — is
        the one email they get. A short grace lets the agent's follow-up lines travel in the
        same email; each reply queues its own check, and only the newest one acts.

        Without an address there is nobody to email: the chat stays open, so a signed-in
        visitor sees the reply when they come back, and the idle sweep ends it later."""
        if not self.visitor_email:
            return
        await enqueue(
            self.end_after_reply, message.id,
            at=datetime.now(timezone.utc) + timedelta(minutes=_REPLY_GRACE_MINUTES),
        )

    async def end_after_reply(self, message_id):
        """Job: end the chat once `message_id` is still the last word and the visitor is still
        away. A later message (the agent's next line, or the visitor coming back to answer)
        means a newer check — or the visitor themselves — takes it from here."""
        if self.status != "Active" or await self.is_online():
            return False
        latest = await self.latest_public_message()
        if latest is None or latest.id != int(message_id):
            return False
        await self.close()
        return True

    async def messages_for_visitor(self, after_id=0, attachment_ttl=_LIVE_ATTACHMENT_TTL):
        """Transcript the visitor may see: public `Message`s only (never internal Notes or
        Tracking), oldest-first, after a cursor. The agent's contact differs from the
        visitor's, so `is_agent` flags who said it."""
        contact = await self.visitor_contact()
        visitor_contact_id = contact.id if contact else None
        Message = get_model("Message")
        q = Q(model="HelpdeskTicket", document=self.ticket_id, message_type="Message") & Q(id__gt=after_id)
        rows = await Message.filter(q).order_by("id ASC").prefetch_related("author", "attachments").all()
        return [_serialize_message(m, visitor_contact_id, attachment_ttl) for m in rows]

    async def serialize_message(self, message):
        """One message in the visitor-facing shape — used to PUSH a new message over the WS
        (no re-fetch). Resolves the visitor contact so `is_agent` is correct for this session."""
        contact = await self.visitor_contact()
        await message.fetch_related("author", "attachments")
        return _serialize_message(message, contact.id if contact else None)

    async def clear_presence(self):
        """Mark the visitor offline immediately (WS disconnected) — drops the Valkey seen-key
        rather than waiting for its TTL to lapse."""
        seen, typing = self._presence_keys()
        aws = get_async_valkey(_PRESENCE_VALKEY)
        await aws.delete(seen)
        await aws.delete(typing)

    async def last_message_id(self):
        """Newest public message id on the ticket — the agent's open collaboration polls this to
        live-refresh when a visitor message lands (the WS push only reaches assignee/followers)."""
        m = await self.latest_public_message()
        return m.id if m else 0

    async def close(self):
        """End the conversation: mark it closed, reset the visitor's widget, and email them
        their copy of it. Every way a chat can end lands here — the idle sweep, an agent
        solving the backing ticket, the close endpoint — so the transcript has one trigger
        rather than one per caller."""
        # Persist a final last_seen for history (live presence was Valkey-only).
        await self.update(status="Closed", last_seen=datetime.now(timezone.utc))
        # The transcript goes out BEFORE the widget is told, so what the widget says about it
        # is what actually happened rather than a promise made ahead of the send. Queuing an
        # email is fast; a failure here must not stop a chat ending or a ticket being solved,
        # so it is logged loudly and the close continues.
        emailed = False
        try:
            emailed = await self.email_transcript()
        except Exception:
            _logger.exception("Live chat transcript failed for session %s", self.id)
        # Tell the open widget the chat ended — with whether a copy is on its way, so the
        # conversation doesn't simply vanish from under someone who is still looking at it.
        try:
            from fullfinity.engine.websocket import publish_to_token

            await publish_to_token(self.token, {
                "type": "closed",
                "transcript_emailed": emailed,
                "email": self.visitor_email if emailed else None,
            })
        except Exception:
            pass

    # ------------------------------------------------------------------ transcript
    async def email_transcript(self):
        """Send the visitor the conversation they just had. Returns True if an email was queued.

        The chat panel is the only place this conversation ever existed for them — closing it
        clears the widget's session token, and there is no history view behind it — so without
        this the record of what they were told is ours alone. The ticket keeps the durable copy;
        this is their copy.

        Deliberately quiet in the cases that would be noise: a session that already sent one, a
        conversation the visitor never spoke in (a bubble opened and abandoned), and a session
        with no address to send to. None of those are errors.
        """
        if self.transcript_sent_at or not self.visitor_email:
            return False
        rows = await self.messages_for_visitor(after_id=0, attachment_ttl=_EMAIL_ATTACHMENT_TTL)
        if not any(not row["is_agent"] for row in rows):
            return False

        EmailTemplate = get_model("EmailTemplate")
        template = await EmailTemplate.filter(identifier="livechat_transcript_email").first()
        if not template:
            # Shipped in data/, so it is present on every install. If a customer deleted it,
            # say so once in the log rather than failing the close it is attached to.
            _logger.warning(
                "Live chat transcript template 'livechat_transcript_email' is missing; "
                "session %s closed without emailing the visitor.", self.id
            )
            return False

        await self.fetch_related("ticket", "company")
        rendered = await template.render_template(
            template, "HelpdeskTicket", self.ticket_id,
            extra_context={
                "visitor_name": self.visitor_name or "",
                # Rendered rows rather than Message records: the widget's own shape, so the
                # email shows exactly what the visitor saw (rich text flattened, notes absent).
                "transcript": rows,
                "conversation_date": self.created_date,
            },
        )
        await get_model("OutgoingMailServer").send_email(
            author=None,
            contact_emails=[self.visitor_email],
            subject=rendered["subject"],
            body=rendered["content"],
            attachments=[],
            tracking_identifier=f"livechat_transcript_{self.id}",
            layout="Branded",
            company=self.company,
            model="HelpdeskTicket",
            document=self.ticket_id,
        )
        await self.update(transcript_sent_at=datetime.now(timezone.utc))
        return True

    # ------------------------------------------------------------------ idle sweep
    async def close_idle_sessions(cls):
        """Cron: end conversations that have gone quiet, so the visitor gets their transcript.

        A chat has no natural end event — agents rarely press Close, and a visitor simply
        closes the tab — so silence is the signal. Three things are required: a visitor still
        AT the widget is waiting for an answer, not finished, and closing under them would
        wipe the conversation they are looking at; a visitor who had the last word is waiting
        on the TEAM, and ending their chat would drop an unanswered question out of the queue
        and mail them a transcript with no answer in it. So a chat ends only once the visitor
        is gone, the last word is ours, and nothing has been said for the widget's window.
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)   # columns are naive UTC
        sessions = await cls.filter(status="Active").prefetch_related("livechat_channel", "ticket").all()
        if not sessions:
            return 0

        # One query for the whole sweep rather than "who spoke last here?" per session — the
        # answer is the same table for all of them.
        rows = await get_model("Message").filter(
            model="HelpdeskTicket",
            document__in=[s.ticket_id for s in sessions],
            message_type="Message",
        ).all()
        last_message = {}
        for row in rows:
            seen = last_message.get(row.document)
            if seen is None or row.id > seen.id:
                last_message[row.document] = row

        closed = 0
        for session in sessions:
            channel = session.livechat_channel
            window = channel.idle_timeout_minutes if channel else _DEFAULT_IDLE_MINUTES
            if not window:
                continue                                  # 0 = never end it automatically
            last = last_message.get(session.ticket_id)
            if _waiting_on_the_team(last, session.ticket.contact_id if session.ticket else None):
                continue                                  # unanswered: stays in the queue
            if await session.is_online():
                continue                                  # still watching; still waiting
            spoke_at = last.created_date if last else session.created_date
            if _naive_utc(spoke_at) > now - timedelta(minutes=window):
                continue
            # One conversation that cannot be closed must not strand every conversation
            # behind it — a sweep that aborts halfway leaves the rest open until the next
            # tick, and then aborts at the same one again.
            try:
                async with savepoint():
                    await session.close()
                    closed += 1
            except Exception:
                _logger.exception("Live chat idle sweep could not close session %s", session.id)
        return closed
