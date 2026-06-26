"""Live chat — a website visitor conversation that IS a helpdesk ticket.

Net-new vs internal chat is only the two things internal chat doesn't need: an anonymous
**visitor identity** (a per-session token instead of a user cookie) and an **embeddable
widget** (served by the routes). Everything else is reused: routing is the team's helpdesk
assignment, the transcript is ordinary `Message`s on the backing `HelpdeskTicket`, and the
agent is notified through the Task B real-time rails (`register_customer_reply`).
"""

import secrets
import re
import html as _htmllib
from datetime import datetime, timezone

from fullfinity.engine.base import *
from fullfinity.engine.config import get_config
from fullfinity.engine.valkey import get_async_valkey


def _html_to_text(value):
    """The chatter stores rich-text HTML; the visitor widget shows plain text, so turn block
    tags into newlines, strip the rest, and decode entities (no '<p>test</p>' in the bubble)."""
    if not value:
        return ""
    text = re.sub(r"(?i)<br\s*/?>", "\n", value)
    text = re.sub(r"(?i)</p\s*>|</div\s*>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return _htmllib.unescape(text).strip()

# Presence is EPHEMERAL — held in Valkey TTL keys, NOT written to Postgres on the (frequent)
# poll. A visitor poll fires every ~3s per open widget; doing a row UPDATE each time (WAL +
# bloat + the record-change hook) is the dominant cost at scale. The TTL window doubles as the
# "online" definition; the key simply lapses when the visitor stops polling.
# The online TTL must outlast the visitor's poll interval. A FOREGROUND widget polls ~every 3s,
# but a BACKGROUNDED browser tab is throttled to ~60s — so a 20s window made an open-but-
# backgrounded visitor flicker offline. 70s comfortably survives the 60s throttle (trade-off:
# "online" can linger up to ~70s after they actually close the widget).
_ONLINE_WINDOW = 70  # seconds the seen-key lives → counts as online
_TYPING_WINDOW = 6   # seconds the typing-key lives → shows "typing…" (only meaningful foreground)
_PRESENCE_VALKEY = "websockets_valkey"


def _signed_view_url(attachment_id, ttl=86400):
    """A relative, HMAC-signed /filestore view URL the cookieless widget can load cross-origin
    (the visitor has no session). Regenerated each poll, but only ever applied to new messages,
    so an image isn't re-fetched. The widget prepends our origin."""
    from fullfinity.engine.core.routes.attachment import generate_signature

    expires = int(datetime.now(timezone.utc).timestamp()) + ttl
    sig = generate_signature(attachment_id, expires)
    return f"/filestore/view/{attachment_id}?expires={expires}&sig={sig}"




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
    button_text = Char(max_length=100, default="Chat with us", description="Button Text")
    color = Char(
        max_length=20,
        default="#4f46e5",
        description="Accent Color",
        hint="Header & button colour (hex). Text auto-contrasts; the panel surfaces follow the "
        "host site's light/dark theme.",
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

    @Model.calculate()
    async def calc_embed_code(self):
        """The <script> snippet to drop on any external site (WordPress, etc.). The website
        itself is handled automatically via /livechat/auto.js, so this is for embedding
        elsewhere. data-db carries the tenant DB so the widget's cookieless cross-origin
        fetches resolve the right database."""
        if not self.id:
            self.embed_code = ""
            return
        base = (get_config("WEB_BASE_URL", "") or "").rstrip("/") or "https://YOUR-DOMAIN"
        db = env_ctx.get().db_name
        color = self.color or "#4f46e5"
        self.embed_code = (
            f'<script src="{base}/livechat/widget.js" '
            f'data-channel="{self.id}" data-db="{db}" data-color="{color}" async></script>'
        )


class LiveChatSession(Model):
    """One visitor conversation. Backed by a `HelpdeskTicket` (channel='Chat'); the
    transcript is `Message`s on that ticket. The `token` is the visitor's bearer for their
    OWN session only — it never grants access to anything else."""

    _verbose_name = "Live Chat Session"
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
        """Anonymous visitor: match/create the Contact by email, then open a fresh Chat ticket +
        session. Identity is only as good as the email they type — see resume_or_start_for_contact
        for the logged-in path."""
        Contact = get_model("Contact")
        contact = None
        if visitor_email:
            contact = await Contact.filter(email=visitor_email).first()
        if not contact:
            contact = (await Contact.create(
                name=visitor_name or "Website Visitor",
                email=visitor_email or None,
            ))[0]
        return await cls._open(livechat_channel, contact, visitor_name, visitor_email)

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

    async def _visitor_contact(self):
        await self.fetch_related("ticket")
        await self.ticket.fetch_related("contact")
        return self.ticket.contact

    async def post_visitor_message(self, body):
        """A visitor message → a public `Message` authored by the visitor contact. The
        ticket's MessageHelpdesk seam (register_customer_reply) notifies the assignee — no
        extra push needed here."""
        contact = await self._visitor_contact()
        await self.touch_seen()
        return (await get_model("Message").create(
            content=body,
            author=contact,
            from_email=self.visitor_email or (contact.email if contact else None),
            message_type="Message",
            model="HelpdeskTicket",
            document=self.ticket_id,
            read=False,
        ))[0]

    async def post_visitor_attachment(self, filename, content_base64):
        """A visitor file upload → an Attachment on the ticket + a public Message linking it, so it
        threads into the agent's chatter (which renders message attachments) and the transcript.
        Same author/notify path as a text message — the agent is pinged either way."""
        contact = await self._visitor_contact()
        await self.touch_seen()
        att_id = await get_model("Attachment").create_from_file(
            content_base64, filename, model="HelpdeskTicket", record=self.ticket_id
        )
        msg = (await get_model("Message").create(
            content="",
            name=filename,
            author=contact,
            from_email=self.visitor_email or (contact.email if contact else None),
            message_type="Message",
            model="HelpdeskTicket",
            document=self.ticket_id,
            read=False,
        ))[0]
        await get_model("FkMessageAttachment").create(message=msg, attachment=att_id)
        return msg

    async def post_agent_reply(self, body, author):
        """An agent reply → a plain public `Message` (NO email — this is live chat, the
        visitor reads it by polling). `author` is the agent User."""
        author_contact = None
        if author is not None:
            await author.fetch_related("contact")
            author_contact = author.contact
        msg = (await get_model("Message").create(
            content=body,
            author=author_contact,
            from_email=author_contact.name if author_contact else "Support",
            message_type="Message",
            model="HelpdeskTicket",
            document=self.ticket_id,
            read=False,
        ))[0]
        return msg

    async def messages_for_visitor(self, after_id=0):
        """Transcript the visitor may see: public `Message`s only (never internal Notes or
        Tracking), oldest-first, after a cursor. The agent's contact differs from the
        visitor's, so `is_agent` flags who said it."""
        contact = await self._visitor_contact()
        visitor_contact_id = contact.id if contact else None
        Message = get_model("Message")
        q = Q(model="HelpdeskTicket", document=self.ticket_id, message_type="Message") & Q(id__gt=after_id)
        rows = await Message.filter(q).order_by("id ASC").prefetch_related("author", "attachments").all()
        out = []
        for m in rows:
            attachments = [
                {
                    "id": a.id,
                    "name": a.name,
                    "mimetype": a.mimetype,
                    "url": _signed_view_url(a.id),  # cookieless: HMAC-signed, no auth needed
                    "is_image": (a.mimetype or "").startswith("image/"),
                }
                for a in (m.attachments or [])
            ]
            out.append({
                "id": m.id,
                "body": _html_to_text(m.content),
                "author_name": m.author.name if m.author else "Support",
                "is_agent": (m.author_id != visitor_contact_id),
                "attachments": attachments,
            })
        return out

    async def last_message_id(self):
        """Newest public message id on the ticket — the agent's open chatter polls this to
        live-refresh when a visitor message lands (the WS push only reaches assignee/followers)."""
        Message = get_model("Message")
        m = (
            await Message.filter(model="HelpdeskTicket", document=self.ticket_id, message_type="Message")
            .order_by("id DESC")
            .first()
        )
        return m.id if m else 0

    async def close(self):
        # Persist a final last_seen for history (live presence was Valkey-only).
        await self.update(status="Closed", last_seen=datetime.now(timezone.utc))
