# SPDX-License-Identifier: Apache-2.0
"""Live chat routes.

Visitor side (PUBLIC, token-scoped, no login): start a session, send a message, and load the
embeddable widget. Live agent replies arrive over a WebSocket (`/livechat/ws`) — the widget does
NOT poll. Visitor writes happen under `elevate()` because the visitor is anonymous; the `token`
confines each request to its own session.

Agent side (INTERNAL): list active sessions and post a reply (a plain Message — no email).

Every visitor write is metered (`_over_limit`): starting a chat creates a Contact and a ticket,
and a message or upload lands in an agent's inbox, so an unmetered public endpoint is a way to
flood both. Limits are per client address and, once a chat exists, per chat.
"""

import json
import logging
import os

from fastapi import Request, WebSocket, WebSocketDisconnect, Query
from fastapi.responses import JSONResponse, Response
from typing import Dict, Any

from fullfinity.engine.base import (
    env_ctx,
    elevate,
    get_model,
    t,
    ConfigurationError,
    UserError,
    AccessError,
    MissingError,
)
from fullfinity.engine.controller import Controller, route
from fullfinity.engine.router import router
from fullfinity.engine.base import client_ip


logger = logging.getLogger(__name__)

# How much one client address / one chat may write per window. A person chatting sends a message
# every few seconds at most and starts a chat or two a day; past these it is a script.
_STARTS_PER_IP = (10, 3600)
_MESSAGES_PER_CHAT = (30, 60)
_MESSAGES_PER_IP = (120, 60)
_UPLOADS_PER_CHAT = (10, 600)
_UPLOADS_PER_IP = (30, 3600)


async def _over_limit(key: str, limit_window: tuple) -> bool:
    """Count one hit on `key` in a fixed window; True once the window holds more than allowed.

    Fails CLOSED: if the counter cannot be read the write is refused — what is being limited is
    anonymous record creation, and "unmetered" is the unsafe answer.
    """
    limit, window = limit_window
    try:
        store = env_ctx.get().valstore("helpdesk_livechat")
        return await store.hit(key, limit, window)
    except Exception:
        logger.exception("helpdesk_livechat: rate-limit store unavailable; refusing the write")
        return True



async def _refuse_if_flooding(*checks):
    """Raise a plain-language UserError when any (key, limit) check is over its limit."""
    for key, limit_window in checks:
        if await _over_limit(key, limit_window):
            raise UserError(t("You're sending too much too quickly. Please wait a moment and try again."))


# The emoji picker's vocabulary is the SAME file the backend app's chat picker imports
# (core/static/src/emoji_groups.json) — one curated set, so a visitor and an agent never see two
# different pickers in one product. The widget is a self-contained script served to third-party
# sites, so it cannot import anything at runtime: the set is baked in at import time instead.
_EMOJI_GROUPS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "core", "static", "src", "emoji_groups.json",
)


def _load_emoji_groups():
    """Read the shared emoji set. A missing/unreadable file is fatal rather than an empty picker:
    the widget would render a button that opens nothing, on the visitor's side of the product,
    where nobody on our side would ever see it."""
    try:
        with open(_EMOJI_GROUPS_PATH, encoding="utf-8") as fh:
            groups = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ConfigurationError(
            t(
                "The emoji set at {path} could not be read ({reason}). It is shared by the chat "
                "composer and the website live-chat widget.",
                path=_EMOJI_GROUPS_PATH,
                reason=exc,
            )
        ) from exc
    if not groups:
        raise ConfigurationError(
            t("The emoji set at {path} is empty.", path=_EMOJI_GROUPS_PATH)
        )
    return groups


@router.websocket("/livechat/ws")
async def livechat_ws(websocket: WebSocket, token: str = Query(...), db: str = Query(...)):
    """The visitor widget's live channel. Cross-origin + cookieless: auth is the session `token`
    (query param, same bearer the HTTP routes use) under the tenant `db`. On connect we send the
    full transcript, then push each new public message via the shared `ws:fanout` (the socket is
    registered under the session token, so `publish_to_token(token, …)` reaches it cross-worker —
    see message_livechat.py). The widget sends `heartbeat` (presence) and `typing` frames; it
    sends messages over HTTP POST (durable), never here. No polling anywhere."""
    from fullfinity.engine.db import DatabaseManager
    from fullfinity.engine.websocket import attach_socket, detach_socket

    dbm = DatabaseManager()

    # Validate the token under the tenant DB before accepting (anonymous → elevate past rules).
    valid = False
    try:
        async with dbm.transaction(db, None):
            with elevate():
                session = await get_model("LiveChatSession").filter(token=token).first()
                valid = bool(session and session.status == "Active")
    except Exception:
        valid = False
    if not valid:
        await websocket.close(code=1008)  # Policy Violation
        return

    await websocket.accept()
    attach_socket(token, websocket)  # keyed by session token → publish_to_token(token, …) delivers here
    try:
        # Fetch the transcript AFTER registering the socket, so a message created in between is
        # pushed live (not lost); the widget dedupes by id.
        async with dbm.transaction(db, None):
            with elevate():
                s = await get_model("LiveChatSession").filter(token=token).first()
                history = await s.messages_for_visitor(after_id=0) if s else []
                if s:
                    await s.touch_seen()
        await websocket.send_text(json.dumps({"type": "history", "messages": history}))
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw) if raw else {}
            except Exception:
                continue
            kind = msg.get("type")
            if kind not in ("heartbeat", "typing"):
                continue
            # Presence/typing are ephemeral Valkey writes; each needs its own DB context since the
            # socket outlives any single transaction.
            try:
                async with dbm.transaction(db, None):
                    with elevate():
                        s = await get_model("LiveChatSession").filter(token=token).first()
                        if s:
                            await (s.mark_typing() if kind == "typing" else s.touch_seen())
            except Exception:
                pass
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        detach_socket(token, websocket)
        # Mark offline immediately rather than waiting out the presence TTL.
        try:
            async with dbm.transaction(db, None):
                with elevate():
                    s = await get_model("LiveChatSession").filter(token=token).first()
                    if s:
                        await s.clear_presence()
        except Exception:
            pass


async def _session_by_token(token: str):
    session = await get_model("LiveChatSession").filter(token=token).first()
    if not session:
        raise MissingError("Chat session not found.")
    return session


async def _current_contact(request: Request):
    """The logged-in portal user's Contact from the access_token cookie, or None if the request
    is anonymous (or a cross-origin embed where our cookie isn't sent). Lets the widget skip the
    name/email form and tie the chat to the visitor's real identity on our own (first-party) site."""
    from fullfinity.engine.api.auth import validate_access_token, resolve_auth_session, current_session_db

    token = request.cookies.get("access_token")
    if not token or not await validate_access_token(token=token, return_json=False):
        return None
    uid = resolve_auth_session(token, current_session_db(request))
    if not uid:
        return None
    user = await get_model("User").filter(id=int(uid)).first()
    if not user:
        return None
    await user.fetch_related("contact")
    return user.contact or None


class LiveChatController(Controller):
    _name = "livechat"

    # ----------------------------------------------------------- visitor (public)
    @route("/livechat/start", methods=["POST"], auth="public")
    async def start(self, request: Request, request_body: Dict[str, Any]):
        channel_id = request_body.get("channel_id")
        if not channel_id:
            raise UserError("This chat widget is not configured correctly. Please contact support.")
        await _refuse_if_flooding((f"start_ip:{client_ip(request)}", _STARTS_PER_IP))
        with elevate():
            channel = await get_model("LiveChatChannel").filter(id=int(channel_id), active=True).first()
            if not channel:
                raise MissingError("Chat widget not found.")
            session = await get_model("LiveChatSession").start(
                channel,
                visitor_name=(request_body.get("name") or "").strip() or None,
                visitor_email=(request_body.get("email") or "").strip() or None,
            )
            # (identity is enforced in LiveChatSession.start — the widget validates too, but the
            # endpoint is public and the model is the boundary that must hold)
            greeting = channel.welcome_message
            # Told at the moment they commit to chatting, before they type — a widget nobody is
            # watching should say so rather than look synchronous and behave like a void.
            offline_notice = None if await channel.has_online_agent() else channel.offline_message
        return JSONResponse(
            status_code=201,
            content={"token": session.token, "greeting": greeting, "offline_notice": offline_notice},
        )

    @route("/livechat/me", methods=["GET"], auth="public")
    async def me(self, request: Request, channel_id: int = 0):
        """First-party identity probe (resume-only — never creates a ticket, so a logged-in
        pageview doesn't spawn one). Returns {authenticated, name, greeting, token?} for a
        logged-in portal user (token present only if they already have an open chat), or {} when
        anonymous / cross-origin. The widget uses it to skip the name/email form and resume by
        identity."""
        if not channel_id:
            return JSONResponse(content={})
        with elevate():
            contact = await _current_contact(request)
            if not contact:
                return JSONResponse(content={})
            channel = await get_model("LiveChatChannel").filter(id=channel_id, active=True).first()
            if not channel:
                return JSONResponse(content={})
            existing = await get_model("LiveChatSession").resume_for_contact(channel, contact)
            out = {"authenticated": True, "name": contact.name, "greeting": channel.welcome_message}
            if existing:
                out["token"] = existing.token
        return JSONResponse(content=out)

    @route("/livechat/start_authenticated", methods=["POST"], auth="public")
    async def start_authenticated(self, request: Request, request_body: Dict[str, Any]):
        """Open (or resume) a chat for the logged-in portal visitor — identity from the cookie,
        no name/email needed. Lazily called when they click 'Start chat', so the ticket is created
        only on real engagement."""
        channel_id = request_body.get("channel_id")
        if not channel_id:
            raise UserError("This chat widget is not configured correctly. Please contact support.")
        with elevate():
            contact = await _current_contact(request)
            if not contact:
                raise AccessError("You must be signed in to start an identified chat.")
            channel = await get_model("LiveChatChannel").filter(id=int(channel_id), active=True).first()
            if not channel:
                raise MissingError("Chat widget not found.")
            session = await get_model("LiveChatSession").resume_or_start_for_contact(channel, contact)
            greeting = channel.welcome_message
            # Told at the moment they commit to chatting, before they type — a widget nobody is
            # watching should say so rather than look synchronous and behave like a void.
            offline_notice = None if await channel.has_online_agent() else channel.offline_message
        return JSONResponse(
            status_code=201,
            content={"token": session.token, "greeting": greeting, "offline_notice": offline_notice},
        )

    @route("/livechat/{token}/message", methods=["POST"], auth="public")
    async def visitor_message(self, request: Request, token: str, request_body: Dict[str, Any]):
        body = (request_body.get("body") or "").strip()
        if not body:
            raise UserError("Empty message.")
        with elevate():
            session = await _session_by_token(token)
            if session.status != "Active":
                raise AccessError("This chat has ended.")
            # Metered after the token resolves, so a guessed token cannot spend a real chat's quota.
            await _refuse_if_flooding(
                (f"msg_chat:{session.id}", _MESSAGES_PER_CHAT),
                (f"msg_ip:{client_ip(request)}", _MESSAGES_PER_IP),
            )
            msg = await session.post_visitor_message(body)
        return JSONResponse(status_code=201, content={"id": msg.id})

    @route("/livechat/{token}/upload", methods=["POST"], auth="public")
    async def visitor_upload(self, request: Request, token: str, request_body: Dict[str, Any]):
        """A visitor file upload (base64 JSON, so it works cookieless cross-origin). Becomes an
        Attachment + Message on the ticket; the agent sees it in the collaboration, the visitor in the
        transcript. Capped to keep an anonymous endpoint from accepting unbounded uploads."""
        filename = (request_body.get("filename") or "file").strip() or "file"
        content = request_body.get("content")
        if not content:
            raise UserError("No file content provided.")
        if len(content) > 14_000_000:  # ~10 MB once base64-decoded
            raise UserError("File too large (max 10 MB).")
        with elevate():
            session = await _session_by_token(token)
            if session.status != "Active":
                raise UserError("This chat session has ended.")
            await _refuse_if_flooding(
                (f"upload_chat:{session.id}", _UPLOADS_PER_CHAT),
                (f"upload_ip:{client_ip(request)}", _UPLOADS_PER_IP),
            )
            msg = await session.post_visitor_attachment(filename, content)
        return JSONResponse(status_code=201, content={"id": msg.id})

    # (Transcript, live messages, presence heartbeat and typing all run over /livechat/ws now —
    # the old GET /poll and POST /typing routes are gone. The visitor never polls.)

    @route("/livechat/widget.js", methods=["GET"], auth="public")
    async def widget_js(self, request: Request):
        # charset is explicit: the script carries emoji and a 👋, and Starlette only defaults
        # a charset for text/* — without it the browser decodes the body in the HOST page's
        # encoding, which on a non-UTF-8 site turns every one of them into mojibake.
        return Response(content=_WIDGET_JS, media_type="application/javascript; charset=utf-8")

    @route("/livechat/auto.js", methods=["GET"], auth="public")
    async def auto_js(self, request: Request):
        """Loaded unconditionally by the Fullfinity website's base template. Serves the
        widget bound to the first PUBLISHED widget, or a no-op when none is published (the
        'Show on Website' toggle). Keeps the website turnkey: install → it just appears."""
        with elevate():
            channel = (
                await get_model("LiveChatChannel")
                .filter(active=True, published=True)
                .order_by("id ASC")
                .first()
            )
            db = env_ctx.get().db_name  # bake the tenant DB so the widget's (cookieless) fetches resolve it
        if not channel:
            return Response(
                content="/* live chat: no published widget */",
                media_type="application/javascript; charset=utf-8",
            )
        import json as _json
        # The accent is emitted ONLY when the widget was given one. Left unset, the script
        # reads the page's own --theme-primary, so the bubble and header wear the installed
        # website theme instead of a colour baked in here.
        color = (
            f"window.__FLC_COLOR__ = {_json.dumps(channel.color)};\n" if channel.color else ""
        )
        js = (
            f"window.__FLC_DB__ = {_json.dumps(db)};\n"
            f"window.__FLC_CHANNEL__ = {channel.id};\n"
            + color
            + _WIDGET_JS
        )
        return Response(content=js, media_type="application/javascript; charset=utf-8")

    # --------------------------------------------------------- agent (internal)
    @route("/api/livechat/sessions", methods=["GET"], auth="internal")
    async def agent_sessions(self, request: Request):
        """Active live-chat sessions for the agent console (most recent first)."""
        sessions = await get_model("LiveChatSession").filter(status="Active").order_by("created_date DESC").all()
        out = []
        for s in sessions:
            out.append({
                "id": s.id,
                "ticket_id": s.ticket_id,
                "visitor_name": s.visitor_name or "Visitor",
                "visitor_email": s.visitor_email,
            })
        return out

    @route("/api/livechat/ticket/{ticket_id}/status", methods=["GET"], auth="internal")
    async def ticket_livechat_status(self, request: Request, ticket_id: int):
        """Visitor presence for a ticket's collaboration — the agent's ticket polls this to drive
        the avatar's online dot + the 'visitor is typing…' row. Returns is_livechat=false
        for ordinary (non-chat) tickets so the collaboration shows nothing."""
        session = (
            await get_model("LiveChatSession")
            .filter(ticket=ticket_id)
            .order_by("created_date DESC")
            .first()
        )
        if not session:
            return JSONResponse(content={"is_livechat": False})
        contact = await session.visitor_contact()
        return JSONResponse(content={
            "is_livechat": True,
            "online": await session.is_online(),
            "typing": await session.is_typing(),
            "status": session.status,
            # Whether a reply can reach them once they have left — the thread says which.
            "can_email": bool(session.visitor_email),
            "visitor_contact_id": contact.id if contact else None,
            "last_message_id": await session.last_message_id(),
        })

    @route("/api/livechat/{session_id}/messages", methods=["GET"], auth="internal")
    async def agent_messages(self, request: Request, session_id: int, after: int = 0):
        session = await get_model("LiveChatSession").filter(id=session_id).first()
        if not session:
            raise MissingError("Session not found.")
        return await session.messages_for_visitor(after_id=after)

    @route("/api/livechat/{session_id}/reply", methods=["POST"], auth="internal")
    async def agent_reply(self, request: Request, session_id: int, request_body: Dict[str, Any]):
        body = (request_body.get("body") or "").strip()
        if not body:
            raise UserError("Empty reply.")
        session = await get_model("LiveChatSession").filter(id=session_id).first()
        if not session:
            raise MissingError("Session not found.")
        user = env_ctx.get().user
        msg = await session.post_agent_reply(body, author=user)
        return JSONResponse(status_code=201, content={"id": msg.id})

    @route("/api/livechat/{session_id}/close", methods=["POST"], auth="internal")
    async def agent_close(self, request: Request, session_id: int):
        session = await get_model("LiveChatSession").filter(id=session_id).first()
        if session:
            await session.close()
        return JSONResponse(content={"closed": session_id})


# Self-contained vanilla-JS widget embedded on an EXTERNAL site via:
#   <script src="https://YOURHOST/livechat/widget.js" data-channel="1"></script>
# No framework dependency (it runs on the customer's site, not ours). It derives our origin
# from its own <script src>, so all fetches hit the right host. Token-scoped + polling.
_WIDGET_JS_TEMPLATE = r"""
(function () {
  var script = document.currentScript;
  var origin = new URL(script.src).origin;
  var channelId = script.getAttribute('data-channel') || window.__FLC_CHANNEL__;
  if (!channelId) { console.warn('[livechat] missing data-channel'); return; }
  // The tenant DB: from data-db on an external embed, or injected by auto.js on our own site.
  // Sent as X-DB-NAME because the widget's fetches are cookieless (work cross-origin).
  var dbName = script.getAttribute('data-db') || window.__FLC_DB__ || null;
  // Optional visitor identity the HOST site already knows (e.g. a logged-in WordPress user).
  // Unverified — treated exactly like the visitor typing it: pre-fills + links the Contact by
  // email, but never grants cross-device identity resume (that needs the first-party cookie).
  var V = window.__FLC_VISITOR__ || {};
  var preName = script.getAttribute('data-name') || V.name || null;
  var preEmail = script.getAttribute('data-email') || V.email || null;

  var token = null, lastId = 0, ws = null, hbTimer = null, seen = {}, started = false, authed = false, prefill = false;
  // Monochrome paperclip (stroke=currentColor) so the attach control follows the theme text
  // colour instead of a full-colour emoji.
  var CLIP = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>';
  // The launcher and send glyphs, inlined from Bootstrap Icons (bi-chat-dots-fill, bi-send-fill)
  // rather than referenced as `bi bi-*` classes: the widget also embeds on customer sites that
  // never load our icon font, where a class-based icon is an empty box. Inlining also means
  // fill="currentColor" applies — which is the thing the emoji they replace could never do. A
  // 💬 is painted by the visitor's OS emoji font (pale grey on Android, blue on Apple), so the
  // launcher ignored the accent's foreground no matter what `color` the rule set.
  var ICON_CHAT = '<svg viewBox="0 0 16 16" width="26" height="26" fill="currentColor" aria-hidden="true"><path d="M16 8c0 3.866-3.582 7-8 7a9 9 0 0 1-2.347-.306c-.584.296-1.925.864-4.181 1.234-.2.032-.352-.176-.273-.362.354-.836.674-1.95.77-2.966C.744 11.37 0 9.76 0 8c0-3.866 3.582-7 8-7s8 3.134 8 7M5 8a1 1 0 1 0-2 0 1 1 0 0 0 2 0m4 0a1 1 0 1 0-2 0 1 1 0 0 0 2 0m3 1a1 1 0 1 0 0-2 1 1 0 0 0 0 2"/></svg>';
  var ICON_SEND = '<svg viewBox="0 0 16 16" width="16" height="16" fill="currentColor" aria-hidden="true"><path d="M15.964.686a.5.5 0 0 0-.65-.65L.767 5.855H.766l-.452.18a.5.5 0 0 0-.082.887l.41.26.001.002 4.995 3.178 3.178 4.995.002.002.26.41a.5.5 0 0 0 .886-.083zm-1.833 1.89L6.637 10.07l-.215-.338a.5.5 0 0 0-.154-.154l-.338-.215 7.494-7.494 1.178-.471z"/></svg>';
  // bi-emoji-smile, inlined for the same reason as the others: a 🙂 painted by the visitor's OS
  // emoji font can't take the composer's muted colour, so the control that inserts emoji is the
  // one thing in the row that wouldn't match it.
  var ICON_EMOJI = '<svg viewBox="0 0 16 16" width="17" height="17" fill="currentColor" aria-hidden="true"><path d="M8 15A7 7 0 1 1 8 1a7 7 0 0 1 0 14m0 1A8 8 0 1 0 8 0a8 8 0 0 0 0 16"/><path d="M4.285 9.567a.5.5 0 0 1 .683.183A3.5 3.5 0 0 0 8 11.5a3.5 3.5 0 0 0 3.032-1.75.5.5 0 1 1 .866.5A4.5 4.5 0 0 1 8 12.5a4.5 4.5 0 0 1-3.898-2.25.5.5 0 0 1 .183-.683M7 6.5C7 7.328 6.552 8 6 8s-1-.672-1-1.5S5.448 5 6 5s1 .672 1 1.5m4 0c0 .828-.448 1.5-1 1.5s-1-.672-1-1.5S9.448 5 10 5s1 .672 1 1.5"/></svg>';
  // The curated emoji set, baked in from core/static/src/emoji_groups.json — the SAME file the
  // backend chat composer's picker imports, so the visitor and the agent pick from one vocabulary.
  var EMOJI_GROUPS = __EMOJI_GROUPS__;

  // The accent. A widget with no colour of its own wears the PAGE's accent — the site theme's
  // --theme-primary, paired with the foreground the same theme declares for it, so an inverted
  // dark theme (white primary, black text on it) reads correctly instead of white-on-white.
  // That pairing is the whole reason this can follow the theme now: reading --theme-primary
  // while computing the text colour ourselves is what used to render white on white.
  // A configured accent (data-color / __FLC_COLOR__) overrides it, and then ON is computed from
  // that colour's luminance so any hex, light or dark, stays legible.
  var ACCENT = script.getAttribute('data-color') || window.__FLC_COLOR__ || '';
  var P = ACCENT || 'var(--theme-primary, #1a1a1a)';
  var ON = !ACCENT ? 'var(--theme-primary-foreground, #ffffff)' : (function (hex) {
    var c = String(hex).replace('#', '');
    if (c.length === 3) c = c[0]+c[0]+c[1]+c[1]+c[2]+c[2];
    var r = parseInt(c.substr(0,2),16), g = parseInt(c.substr(2,2),16), b = parseInt(c.substr(4,2),16);
    return (0.299*r + 0.587*g + 0.114*b) / 255 > 0.62 ? '#1f2937' : '#ffffff';
  })(ACCENT);
  // Every other value is a theme role too, each with the literal it used to hardcode as its
  // fallback: on a Fullfinity site the --theme-* vars apply (light or dark, per the installed
  // theme), and on an external site with no theme the widget renders exactly as before.
  // Hardcoded rgba(0,0,0,…) hairlines were the other half of the problem — invisible on a dark
  // theme, and unable to follow a palette on a light one.
  var SURF = 'var(--theme-surface, #ffffff)';
  var BG = 'var(--theme-background, #f6f7f9)';
  var TXT = 'var(--theme-text, #1f2937)';
  var MUT = 'var(--theme-text_muted, #6b7280)';
  var BRD = 'var(--theme-border, rgba(0,0,0,.12))';
  var BAND = 'var(--theme-band, rgba(0,0,0,.05))';
  var BAD = 'var(--theme-danger, #d64545)';
  var OKC = 'var(--theme-success, #22c55e)';
  var FONT = 'var(--theme-body_font, -apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif)';
  // Radius steps off the theme's own scale, so a square theme gets a square panel.
  var RAD = 'var(--theme-radius-lg, 12px)';        // inputs, send button, attachments
  var RADX = 'var(--theme-radius-xl, 16px)';       // the panel and the message bubbles

  var css = ''
    // --ff-bottom-chrome is how much of the bottom edge the host page has already claimed (the
    // website's admin toolbar publishes its own height there). Unset everywhere else — including
    // every external embed — so the fallback of 0px is the normal case, not the exception.
    + '.flc-bubble{position:fixed;right:22px;bottom:calc(22px + var(--ff-bottom-chrome, 0px));width:60px;height:60px;border-radius:50%;background:'+P+';color:'+ON+';border:0;cursor:pointer;box-shadow:var(--theme-shadow-md, 0 8px 24px rgba(0,0,0,.22));display:flex;align-items:center;justify-content:center;z-index:2147483000;transition:transform .15s ease,box-shadow .15s ease;}'
    + '.flc-bubble:hover{transform:translateY(-2px) scale(1.04);box-shadow:var(--theme-shadow-lg, 0 12px 30px rgba(0,0,0,.28));background:'+P+';color:'+ON+';}'
    + '.flc-panel{position:fixed;right:22px;bottom:calc(96px + var(--ff-bottom-chrome, 0px));width:374px;max-width:calc(100vw - 32px);height:560px;max-height:calc(100vh - 130px);background:'+SURF+';color:'+TXT+';border-radius:'+RADX+';box-shadow:var(--theme-shadow-lg, 0 18px 50px rgba(0,0,0,.25));display:none;flex-direction:column;overflow:hidden;z-index:2147483000;font-family:'+FONT+';animation:flc-up .18s ease-out;}'
    + '@keyframes flc-up{from{opacity:0;transform:translateY(14px) scale(.98);}to{opacity:1;transform:none;}}'
    + '.flc-head{background:'+P+';color:'+ON+';padding:16px 18px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex:0 0 auto;}'
    + '.flc-h-title{font-weight:700;font-size:15px;display:flex;align-items:center;gap:8px;}'
    + '.flc-h-sub{font-size:12px;opacity:.82;margin-top:3px;}'
    + '.flc-dot{width:8px;height:8px;border-radius:50%;background:'+OKC+';box-shadow:0 0 0 2px rgba(255,255,255,.4);}'
    + '.flc-x{background:transparent;border:0;color:'+ON+';opacity:.85;cursor:pointer;font-size:22px;line-height:1;padding:0 4px;}'
    + '.flc-x:hover{opacity:1;color:'+ON+';}'
    + '.flc-body{flex:1;overflow-y:auto;padding:16px;background:'+BG+';display:flex;flex-direction:column;gap:8px;}'
    + '.flc-body::-webkit-scrollbar{width:8px;}.flc-body::-webkit-scrollbar-thumb{background:'+BRD+';border-radius:8px;}'
    + '.flc-row{display:flex;align-items:flex-end;gap:8px;}'
    + '.flc-row.me{justify-content:flex-end;}'
    + '.flc-av{width:28px;height:28px;border-radius:50%;background:'+P+';color:'+ON+';font-size:10px;font-weight:700;display:flex;align-items:center;justify-content:center;flex:0 0 auto;}'
    + '.flc-msg{max-width:78%;padding:9px 13px;border-radius:'+RADX+';font-size:14px;line-height:1.45;word-wrap:break-word;white-space:pre-wrap;}'
    + '.flc-them{background:'+SURF+';color:'+TXT+';border:1px solid '+BRD+';border-bottom-left-radius:5px;}'
    + '.flc-me{background:'+P+';color:'+ON+';border-bottom-right-radius:5px;}'
    // `position:relative` anchors the emoji popover to the composer, so it opens over the
    // conversation and can never escape the panel on a phone.
    // A BLOCK (the box inside does the arranging) — openConversation shows it with
    // `display:block` for that reason; the two have to agree.
    + '.flc-foot{position:relative;display:block;padding:12px;border-top:1px solid '+BRD+';background:'+SURF+';flex:0 0 auto;}'
    // ONE bordered box holds the text and every control. Three separately-outlined things in a
    // row — a field, two icon buttons, a filled send button — read as a toolbar, and spent a
    // sixth of a 374px panel on chrome before a word was typed. Inside one box the field IS the
    // composer and the buttons are things in it, so the text starts at the left edge.
    // `flex-end` because the box GROWS: the controls stay on the bottom line with the newest
    // text rather than drifting to the middle of a four-line message. min-height keeps a
    // one-line composer as tall as the controls it holds.
    + '.flc-box{display:flex;align-items:flex-end;gap:2px;min-height:42px;padding:4px;border:1px solid '+BRD+';border-radius:'+RADX+';background:'+BG+';box-sizing:border-box;}'
    // The focus ring belongs to the box now — the textarea inside has no border of its own.
    + '.flc-box:focus-within{border-color:'+P+';}'
    // A textarea, not an input: a support message is a paragraph as often as it is a line, and a
    // single-line input made a newline unrepresentable (Enter could only ever send). It auto-grows
    // to ~5 lines, then scrolls — the conversation above must not be squeezed out by the composer.
    + '.flc-foot textarea{flex:1;min-width:0;min-height:30px;border:0;background:transparent;padding:6px 6px 6px 8px;font-size:14px;line-height:1.4;outline:none;color:'+TXT+';font-family:inherit;resize:none;overflow-y:auto;max-height:120px;box-sizing:border-box;}'
    + '.flc-send{width:32px;height:32px;flex:0 0 auto;border:0;border-radius:'+RAD+';background:'+P+';color:'+ON+';cursor:pointer;display:flex;align-items:center;justify-content:center;}'
    + '.flc-send:hover{background:'+P+';color:'+ON+';}'
    // Attach and emoji are quiet 30px glyphs inside the box, not 38px buttons beside it: they
    // are things the visitor MAY reach for, and the message is what the composer is for.
    + '.flc-attach,.flc-emoji{flex:0 0 auto;width:30px;height:30px;padding:0;border:0;background:transparent;border-radius:'+RAD+';display:flex;align-items:center;justify-content:center;cursor:pointer;color:'+MUT+';}'
    + '.flc-attach:hover,.flc-emoji:hover,.flc-emoji.flc-on{color:'+TXT+';}'
    + '.flc-pop{position:absolute;left:12px;right:12px;bottom:calc(100% + 8px);background:'+SURF+';border:1px solid '+BRD+';border-radius:'+RADX+';box-shadow:var(--theme-shadow-lg, 0 12px 30px rgba(0,0,0,.22));display:none;flex-direction:column;overflow:hidden;z-index:1;}'
    + '.flc-pop.flc-on{display:flex;}'
    + '.flc-pop-tabs{display:flex;border-bottom:1px solid '+BRD+';flex:0 0 auto;}'
    + '.flc-pop-tab{flex:1;border:0;background:transparent;padding:8px 0;font-size:16px;line-height:1;cursor:pointer;border-bottom:2px solid transparent;font-family:inherit;}'
    + '.flc-pop-tab.flc-on{border-bottom-color:'+P+';background:'+BAND+';}'
    + '.flc-pop-grid{display:grid;grid-template-columns:repeat(8,1fr);gap:2px;padding:8px;overflow-y:auto;max-height:192px;}'
    + '.flc-pop-grid::-webkit-scrollbar{width:8px;}.flc-pop-grid::-webkit-scrollbar-thumb{background:'+BRD+';border-radius:8px;}'
    + '.flc-pop-em{border:0;background:transparent;font-size:20px;line-height:1;padding:5px 0;border-radius:'+RAD+';cursor:pointer;font-family:inherit;}'
    + '.flc-pop-em:hover{background:'+BAND+';color:'+TXT+';}'
    + '.flc-att-img{max-width:200px;max-height:220px;border-radius:'+RAD+';margin-top:4px;cursor:pointer;display:block;object-fit:cover;}'
    + '.flc-att-file{display:inline-flex;align-items:center;gap:5px;margin-top:4px;font-size:13px;font-weight:600;text-decoration:none;color:inherit;}'
    // Every :hover here restates its colour, and that is not redundant. The widget renders
    // inside the HOST page's stylesheet, where a plain `a:hover{color:…}` (0,1,1) outranks our
    // class (0,1,0) and repaints the link on hover — this one took the site theme's near-black
    // link colour on a near-black bubble and vanished under the cursor. A base colour is safe
    // (our class beats a bare `a`); it is the pseudo-class states that have to be claimed.
    + '.flc-att-file:hover{text-decoration:underline;color:inherit;}'
    + '.flc-pre{flex:1;display:flex;flex-direction:column;justify-content:center;gap:10px;padding:26px 22px;text-align:center;}'
    + '.flc-pre-icon{width:56px;height:56px;border-radius:50%;background:'+P+';color:'+ON+';display:flex;align-items:center;justify-content:center;margin:0 auto 4px;}'
    + '.flc-pre h3{margin:0;font-size:18px;color:'+TXT+';font-family:var(--theme-heading_font, inherit);}'
    + '.flc-pre p{margin:0 0 6px;font-size:13px;color:'+MUT+';}'
    + '.flc-pre input{width:100%;box-sizing:border-box;padding:11px 13px;border:1px solid '+BRD+';border-radius:'+RAD+';font-size:14px;background:'+BG+';color:'+TXT+';outline:none;font-family:inherit;}'
    + '.flc-pre input:focus{border-color:'+P+';}'
    + '.flc-pre input.flc-bad{border-color:'+BAD+';}'
    + '.flc-err{color:'+BAD+';font-size:13px;text-align:left;margin:-2px 0 2px;}'
    + '.flc-offline{margin:8px 4px;padding:9px 11px;border-radius:'+RAD+';font-size:13px;line-height:1.45;background:'+BAND+';color:'+MUT+';}'
    // Inside the ended-notice, so it reads as that line's own next step rather than a second
    // primary action competing with the composer that is no longer there.
    + '.flc-restart{display:block;margin-top:8px;padding:0;border:0;background:transparent;color:'+TXT+';font:inherit;font-weight:600;text-decoration:underline;cursor:pointer;}'
    + '.flc-restart:hover{color:'+TXT+';background:transparent;}'
    + '.flc-go{width:100%;margin-top:4px;padding:12px;border:0;border-radius:'+RAD+';background:'+P+';color:'+ON+';font-weight:600;font-size:14px;cursor:pointer;font-family:inherit;}'
    + '.flc-go:hover{background:'+P+';color:'+ON+';}'
    // On a phone the conversation IS the screen, not a card floating over it. `inset:0` drops
    // the desktop offsets (the clamped 374px card was leaving a 16px gutter of page showing on
    // every side), and `100dvh` measures the viewport as the URL bar actually leaves it, so the
    // composer doesn't sit under browser chrome when the bar is expanded. `height:100%` stays
    // in front of it as the fallback for anything without dvh.
    + '@media (max-width:640px){'
    +   '.flc-panel{inset:0;width:auto;max-width:none;height:100%;height:100dvh;max-height:none;border-radius:0;box-shadow:none;}'
    // The launcher is redundant once the panel owns the screen — and it sat ON TOP of the
    // conversation. The page behind must not scroll under a full-screen panel either.
    +   '.flc-open .flc-bubble{display:none;}'
    +   '.flc-open{overflow:hidden;}'
    // Clear of the home indicator, and 16px inputs — anything smaller and iOS Safari zooms
    // the whole page in on focus, which a fixed full-screen panel never recovers from.
    +   '.flc-foot{padding-bottom:calc(12px + env(safe-area-inset-bottom));}'
    +   '.flc-foot textarea,.flc-pre input{font-size:16px;}'
    + '}';
  var style = document.createElement('style'); style.textContent = css; document.head.appendChild(style);

  var bubble = document.createElement('button'); bubble.className = 'flc-bubble'; bubble.innerHTML = ICON_CHAT;
  bubble.setAttribute('aria-label', 'Chat with us');
  var panel = document.createElement('div'); panel.className = 'flc-panel';
  panel.innerHTML =
      '<div class="flc-head"><div><div class="flc-h-title"><span class="flc-dot"></span>Chat with us</div><div class="flc-h-sub">We typically reply in a few minutes</div></div><button class="flc-x" id="flc-x" aria-label="Close">×</button></div>'
    + '<div class="flc-pre" id="flc-pre"><div class="flc-pre-icon">' + ICON_CHAT + '</div><h3>Hi there 👋</h3><p>Tell us a bit about you to get started.</p><input id="flc-name" placeholder="Your name"><input id="flc-email" type="email" placeholder="Email"><div class="flc-err" id="flc-err" style="display:none"></div><button class="flc-go" id="flc-go">Start chat</button></div>'
    + '<div class="flc-body" id="flc-body" style="display:none"></div>'
    + '<div class="flc-foot" id="flc-foot" style="display:none"><div class="flc-pop" id="flc-pop"></div>'
    +   '<div class="flc-box"><textarea id="flc-input" rows="1" placeholder="Type a message…"></textarea>'
    +     '<label class="flc-attach" id="flc-attach" title="Attach a file">' + CLIP + '<input type="file" id="flc-file" style="display:none"></label>'
    +     '<button class="flc-emoji" id="flc-emoji" type="button" aria-label="Emoji" aria-expanded="false" title="Emoji">' + ICON_EMOJI + '</button>'
    +     '<button class="flc-send" id="flc-send" type="button" aria-label="Send">' + ICON_SEND + '</button>'
    +   '</div></div>';
  document.body.appendChild(bubble); document.body.appendChild(panel);
  // Looked up here, with the rest of the panel: an external embed resuming a stored session
  // calls openConversation while this script is still running top-to-bottom, so anything it
  // touches has to already exist. Assigned further down, the composer was `undefined` there.
  var input = document.getElementById('flc-input');

  // Persist the session token per widget so a reload / revisit CONTINUES the same
  // conversation (and ticket) instead of starting a new one each time.
  var storeKey = 'flc_token_' + channelId;
  // Avatar letters come from the server (author_initials), computed by the one rule every
  // surface uses; a message the widget writes itself (the greeting) is from Support.
  function initials(m) {
    return m.author_initials || 'S';
  }
  // Paperclip + filename link — the shared chip for non-image attachments and for image
  // thumbnails that fail to load.
  function fileChip(a) {
    var link = document.createElement('a'); link.className = 'flc-att-file'; link.href = origin + a.url; link.target = '_blank';
    link.innerHTML = CLIP; link.appendChild(document.createTextNode(' ' + (a.name || 'file')));
    return link;
  }
  function add(m, mine) {
    // A message with neither text nor a file has nothing to draw, and an empty bubble is not
    // empty on screen — it is its own padding in the accent colour, a blob in the middle of
    // the visitor's conversation. Never render one.
    if (!m.body && !(m.attachments || []).length) return;
    var b = document.getElementById('flc-body');
    var row = document.createElement('div'); row.className = 'flc-row' + (mine ? ' me' : '');
    if (!mine) {
      var av = document.createElement('div'); av.className = 'flc-av'; av.textContent = initials(m); row.appendChild(av);
    }
    var d = document.createElement('div'); d.className = 'flc-msg ' + (mine ? 'flc-me' : 'flc-them');
    if (m.body) { var t = document.createElement('div'); t.textContent = m.body; d.appendChild(t); }
    (m.attachments || []).forEach(function (a) {
      if (a.is_image) {
        var img = document.createElement('img'); img.className = 'flc-att-img'; img.src = origin + a.url; img.alt = a.name || '';
        img.onclick = function () { window.open(origin + a.url, '_blank'); };
        // A thumbnail that can't load (expired/blocked signed URL, gone file) degrades to the
        // same paperclip chip every non-image gets — never a broken-image placeholder.
        img.onerror = function () { if (img.parentNode === d) d.replaceChild(fileChip(a), img); };
        d.appendChild(img);
      } else {
        d.appendChild(fileChip(a));
      }
    });
    row.appendChild(d);
    b.appendChild(row); b.scrollTop = b.scrollHeight;
  }
  function api(path, opts) {
    opts = opts || {}; opts.credentials = 'omit';
    var h = { 'Content-Type': 'application/json' };
    if (dbName) h['X-DB-NAME'] = dbName;
    opts.headers = Object.assign(h, opts.headers || {});
    return fetch(origin + path, opts).then(function (r) { return r.json(); });
  }
  // First-party only: sends our auth cookie so the server can identify a logged-in portal user.
  function authFetch(path, opts) {
    opts = opts || {}; opts.credentials = 'include';
    var h = { 'Content-Type': 'application/json' };
    if (dbName) h['X-DB-NAME'] = dbName;
    opts.headers = Object.assign(h, opts.headers || {});
    return fetch(origin + path, opts).then(function (r) { return r.json(); });
  }
  // Fully-known visitor (logged-in, or host-asserted with BOTH name and email): greet by name and
  // drop the fields. Never called on a partial identity — the form must still collect the rest.
  function personalize(name) {
    var n = document.getElementById('flc-name'); if (n) n.style.display = 'none';
    var e = document.getElementById('flc-email'); if (e) e.style.display = 'none';
    var pre = document.getElementById('flc-pre');
    var first = (name || '').trim().split(/\s+/)[0] || 'there';
    var h3 = pre.querySelector('h3'); if (h3) h3.textContent = 'Hi ' + first + ' 👋';
    var p = pre.querySelector('p'); if (p) p.textContent = 'Start a conversation with our team.';
  }
  function closeWS() {
    if (hbTimer) { clearInterval(hbTimer); hbTimer = null; }
    if (ws) { try { ws.onclose = null; ws.close(); } catch (e) {} ws = null; }
  }
  function resetToStart() {
    showPicker(false);
    document.getElementById('flc-body').innerHTML = '';
    document.getElementById('flc-body').style.display = 'none';
    document.getElementById('flc-foot').style.display = 'none';
    document.getElementById('flc-pre').style.display = 'flex';
    var sub = panel.querySelector('.flc-h-sub');
    if (sub) sub.textContent = 'We typically reply in a few minutes';
    var dot = panel.querySelector('.flc-dot');
    if (dot) dot.style.background = '';
  }
  // Drop the session without touching the screen — what is on it is the conversation that
  // just ended, and the visitor is still reading it. `resetToStart` is the screen half, and
  // it runs on the next open.
  function endSession() {
    closeWS();
    try { localStorage.removeItem(storeKey); } catch (e) {}
    token = null; lastId = 0; seen = {}; started = false;
  }
  // A chat that ends while the visitor is looking at it used to blank itself: the transcript
  // vanished, the composer disappeared, and nothing said why. The conversation stays on screen
  // instead, with a line saying it ended and where their copy went. The panel resets to the
  // start form the next time it is opened, not underneath them.
  function conversationEnded(frame) {
    endSession();
    resetOnOpen = true;
    document.getElementById('flc-foot').style.display = 'none';
    showPicker(false);
    var note = document.createElement('div');
    note.className = 'flc-offline';
    note.textContent = frame && frame.transcript_emailed && frame.email
      ? 'This conversation has ended. We\u2019ve emailed a copy to ' + frame.email + '.'
      : 'This conversation has ended.';
    // Without this the panel is a dead end: it says the chat is over and offers only the ✕,
    // so starting another one means discovering that closing and reopening resets it.
    var again = document.createElement('button');
    again.className = 'flc-restart';
    again.type = 'button';
    again.textContent = 'Start a new chat';
    again.onclick = function (e) { e.preventDefault(); resetOnOpen = false; resetToStart(); };
    note.appendChild(again);
    var body = document.getElementById('flc-body');
    body.appendChild(note);
    body.scrollTop = body.scrollHeight;
    var sub = panel.querySelector('.flc-h-sub');
    if (sub) sub.textContent = 'Chat ended';
    var dot = panel.querySelector('.flc-dot');
    if (dot) dot.style.background = '#9aa0a6';
  }

  // Render a message once (dedupe by id — history and live pushes can overlap on reconnect).
  function handleMsg(m) {
    if (!m) return;
    if (m.id != null) { if (seen[m.id]) return; seen[m.id] = 1; if (m.id > lastId) lastId = m.id; }
    add(m, !m.is_agent);
  }
  function connectWS() {
    if (!token) return;
    closeWS();
    var url = origin.replace(/^http/, 'ws') + '/livechat/ws?token=' + encodeURIComponent(token) + (dbName ? '&db=' + encodeURIComponent(dbName) : '');
    ws = new WebSocket(url);
    ws.onmessage = function (e) {
      var d; try { d = JSON.parse(e.data); } catch (x) { return; }
      if (d.type === 'history') { (d.messages || []).forEach(handleMsg); }
      else if (d.type === 'message') { handleMsg(d.message); }
      else if (d.type === 'closed') { conversationEnded(d); }
    };
    ws.onclose = function () { ws = null; if (token && started) setTimeout(connectWS, 3000); };
    if (hbTimer) clearInterval(hbTimer);
    hbTimer = setInterval(function () { if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'heartbeat' })); }, 25000);
  }
  function openConversation(greeting, offlineNotice) {
    document.getElementById('flc-pre').style.display = 'none';
    document.getElementById('flc-body').style.display = 'flex';
    // `block`, matching the stylesheet — an inline `flex` here would make the composer a flex
    // ROW again, and the box inside it a flex ITEM sized to its own content rather than the
    // panel's width. Nothing errors; the composer just stops short of the right edge.
    document.getElementById('flc-foot').style.display = 'block';
    started = true;
    if (greeting) add({ body: greeting, author_name: 'Support' }, false);
    // Nobody is watching the widget: say so before they type, and reset the header's
    // "replies in a few minutes" promise we can't keep right now.
    if (offlineNotice) {
      var note = document.createElement('div');
      note.className = 'flc-offline';
      note.textContent = offlineNotice;
      document.getElementById('flc-body').appendChild(note);
      var sub = panel.querySelector('.flc-h-sub');
      if (sub) sub.textContent = "We're offline right now";
      var dot = panel.querySelector('.flc-dot');
      if (dot) dot.style.background = '#9aa0a6';
    }
    grow();      // first measurable moment: the composer is on screen now
    connectWS(); // transcript arrives on connect, then live pushes — no polling
  }
  // The open state is flagged on <html> because the bubble PRECEDES the panel in the DOM, so no
  // sibling selector can reach it — and it's what the mobile rules key on to hide the launcher
  // and freeze the page behind. Namespaced so it can't collide with the host site's classes.
  var resetOnOpen = false;
  function toggle(open) {
    if (open && resetOnOpen) { resetOnOpen = false; resetToStart(); }
    panel.style.display = open ? 'flex' : 'none';
    document.documentElement.classList.toggle('flc-open', open);
    if (!open) showPicker(false);
  }
  bubble.onclick = function () { toggle(panel.style.display !== 'flex'); };
  document.getElementById('flc-x').onclick = function () { toggle(false); };
  function onStarted(d) {
    // A refusal (a flood limit, a misconfigured widget) comes back as {error, details} with no
    // token: show it on the form instead of opening a conversation that cannot send.
    if (!d || !d.token) { showErr((d && d.details) || 'The chat could not be started. Please try again.', []); return; }
    token = d.token; try { localStorage.setItem(storeKey, token); } catch (e) {} openConversation(d.greeting, d.offline_notice);
  }
  // Name + email are REQUIRED to open a chat. Without an address an agent's reply has nowhere to
  // go once the visitor closes the tab (the live push is gone with the session, and the email
  // fallback has no recipient), and every anonymous visitor would mint a duplicate contact.
  function showErr(msg, badIds) {
    var box = document.getElementById('flc-err');
    if (box) { box.textContent = msg; box.style.display = ''; }
    ['flc-name', 'flc-email'].forEach(function (id) {
      var el = document.getElementById(id);
      if (el) el.className = badIds.indexOf(id) >= 0 ? 'flc-bad' : '';
    });
  }
  document.getElementById('flc-go').onclick = function () {
    // Lazy create: the ticket is opened only now (on engagement), never on pageview.
    if (authed) {
      authFetch('/livechat/start_authenticated', { method: 'POST', body: JSON.stringify({ channel_id: channelId }) }).then(onStarted);
      return;
    }
    // prefill -> the host-asserted identity; otherwise whatever the visitor typed.
    var name = (prefill ? preName : document.getElementById('flc-name').value) || '';
    var email = (prefill ? preEmail : document.getElementById('flc-email').value) || '';
    name = name.trim(); email = email.trim();
    if (!name) { showErr('Please enter your name.', ['flc-name']); return; }
    if (!email) { showErr('Please enter your email so we can reply.', ['flc-email']); return; }
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) { showErr('That email address looks incomplete.', ['flc-email']); return; }
    showErr('', []);
    document.getElementById('flc-err').style.display = 'none';
    api('/livechat/start', { method: 'POST', body: JSON.stringify({ channel_id: channelId, name: name, email: email }) }).then(onStarted);
  };

  function anonResume() {
    // 1. This browser already has a conversation? Resume it.
    var saved = null;
    try { saved = localStorage.getItem(storeKey); } catch (e) {}
    if (saved) { token = saved; openConversation(null); return; }
    // 2. Host site asserted a COMPLETE identity (e.g. a logged-in WordPress user)? Skip the form;
    //    the ticket is created lazily on Start. Unverified, so no cross-device resume.
    if (preEmail && preName) { prefill = true; personalize(preName); return; }
    // 3. A partial assertion pre-fills the form but never skips it — both fields are required.
    if (preName) { var n = document.getElementById('flc-name'); if (n) n.value = preName; }
    if (preEmail) { var e = document.getElementById('flc-email'); if (e) e.value = preEmail; }
    // 4. Plain anonymous: the default name/email form stays.
  }
  // First-party (our own site): probe whether the visitor is a logged-in portal user. If so,
  // resume their identity-linked chat (across devices) or show a one-click personalized start —
  // verified identity wins over any stale token or host-asserted name. Cross-origin embeds skip
  // the probe (our auth cookie isn't sent there) and use the token / prefill / form flow.
  if (origin === window.location.origin) {
    authFetch('/livechat/me?channel_id=' + channelId).then(function (d) {
      if (d && d.token) { onStarted(d); }
      else if (d && d.authenticated) { authed = true; personalize(d.name); }
      else { anonResume(); }
    }).catch(anonResume);
  } else {
    anonResume();
  }
  // The composer is one line until the message needs more, then grows to the CSS max-height and
  // scrolls. Measured from `auto` each time so deleting a line shrinks it back.
  function grow() {
    input.style.height = 'auto';
    // A hidden element measures 0, and the panel is display:none until the launcher is
    // clicked. Writing that 0 back pinned the composer shut — a one-line box collapsed to
    // nothing, its placeholder clipped behind the scrollbar the overflow then produced.
    // `auto` above is already the correct one-row height, so leaving it alone is right.
    var wanted = input.scrollHeight;
    if (!wanted) return;
    input.style.height = Math.min(wanted, 120) + 'px';
  }
  function send() {
    var v = input.value.trim(); if (!v || !token) return;
    input.value = ''; grow();
    // POST is durable; the message echoes back over the WS (with its id) and renders there.
    api('/livechat/' + token + '/message', { method: 'POST', body: JSON.stringify({ body: v }) }).catch(function () {});
  }
  document.getElementById('flc-send').onclick = send;
  // Attachments: read the file as base64 and POST it; the new message (with the attachment URL)
  // echoes back over the WS, so we don't render it optimistically.
  document.getElementById('flc-file').onchange = function (e) {
    var f = e.target.files && e.target.files[0]; e.target.value = '';
    if (!f || !token) return;
    if (f.size > 10 * 1024 * 1024) { add({ body: 'That file is too large (max 10 MB).', author_name: 'Support' }, false); return; }
    var reader = new FileReader();
    reader.onload = function () {
      var b64 = String(reader.result).split(',')[1] || '';
      api('/livechat/' + token + '/upload', { method: 'POST', body: JSON.stringify({ filename: f.name, content: b64 }) }).catch(function () {});
    };
    reader.readAsDataURL(f);
  };
  var typingSentAt = 0;
  function reportTyping() {
    if (!ws || ws.readyState !== 1) return;
    var now = Date.now();
    if (now - typingSentAt < 2500) return; // throttle
    typingSentAt = now;
    try { ws.send(JSON.stringify({ type: 'typing' })); } catch (e) {}
  }
  input.addEventListener('input', function () { grow(); reportTyping(); });
  // Enter sends, Shift+Enter (or any modifier) writes a newline — the convention every chat app
  // shares. On a touch keyboard Return is a newline and the send button does the sending: a phone
  // has no Shift+Enter, so the desktop rule would leave a multi-line message unwritable there.
  // `isComposing` guards an IME: the Enter that commits a candidate must not also send.
  var COARSE = !!(window.matchMedia && window.matchMedia('(pointer: coarse)').matches);
  input.addEventListener('keydown', function (e) {
    if (e.key !== 'Enter' || e.isComposing || e.keyCode === 229) return;
    if (e.shiftKey || e.ctrlKey || e.metaKey || e.altKey || COARSE) return;  // newline
    e.preventDefault();
    send();
  });

  // ---------------------------------------------------------------- emoji picker
  var pop = document.getElementById('flc-pop');
  var emojiBtn = document.getElementById('flc-emoji');
  var popBuilt = false;
  function insertEmoji(ch) {
    var start = input.selectionStart, end = input.selectionEnd, v = input.value;
    // Insert at the caret rather than appending: the visitor may be editing mid-message.
    input.value = v.slice(0, start) + ch + v.slice(end);
    var caret = start + ch.length;
    input.focus();
    input.setSelectionRange(caret, caret);
    grow(); reportTyping();
  }
  function buildPop() {
    if (popBuilt) return; popBuilt = true;
    var tabs = document.createElement('div'); tabs.className = 'flc-pop-tabs';
    var grid = document.createElement('div'); grid.className = 'flc-pop-grid';
    function show(group, tab) {
      grid.innerHTML = '';
      Array.prototype.forEach.call(tabs.children, function (el) { el.className = 'flc-pop-tab'; });
      tab.className = 'flc-pop-tab flc-on';
      group.emojis.forEach(function (ch) {
        var b = document.createElement('button');
        b.type = 'button'; b.className = 'flc-pop-em'; b.textContent = ch;
        // The picker stays open after a pick — a reaction is rarely one emoji.
        b.onclick = function (ev) { ev.preventDefault(); insertEmoji(ch); };
        grid.appendChild(b);
      });
      grid.scrollTop = 0;
    }
    EMOJI_GROUPS.forEach(function (g, i) {
      var tab = document.createElement('button');
      tab.type = 'button'; tab.className = 'flc-pop-tab'; tab.textContent = g.icon;
      tab.title = g.label; tab.setAttribute('aria-label', g.label);
      tab.onclick = function (ev) { ev.preventDefault(); show(g, tab); };
      tabs.appendChild(tab);
      // Synchronously, not on a timer: the grid must be there in the same frame the popover
      // appears, or the first open flashes an empty box.
      if (i === 0) show(g, tab);
    });
    pop.appendChild(tabs); pop.appendChild(grid);
  }
  function showPicker(open) {
    if (open) buildPop();
    pop.classList.toggle('flc-on', open);
    emojiBtn.classList.toggle('flc-on', open);
    emojiBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
  }
  emojiBtn.onclick = function (e) { e.preventDefault(); showPicker(!pop.classList.contains('flc-on')); };
  // A click anywhere else — including into the conversation — closes it, the way every popover
  // behaves. The composer itself is exempt so typing beside an open picker doesn't dismiss it.
  document.addEventListener('click', function (e) {
    if (!pop.classList.contains('flc-on')) return;
    if (pop.contains(e.target) || emojiBtn.contains(e.target) || e.target === input) return;
    showPicker(false);
  });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') showPicker(false); });
})();
"""

# Baked once at import: the widget is served to anonymous visitors on every page view, so the
# emoji set is not re-read (or re-serialised) per request.
_WIDGET_JS = _WIDGET_JS_TEMPLATE.replace(
    "__EMOJI_GROUPS__", json.dumps(_load_emoji_groups(), ensure_ascii=False)
)
