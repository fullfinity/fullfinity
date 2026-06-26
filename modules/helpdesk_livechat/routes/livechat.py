"""Live chat routes.

Visitor side (PUBLIC, token-scoped, no login): start a session, send a message, poll for
agent replies, and load the embeddable widget. Visitor writes happen under `elevate()`
because the visitor is anonymous; the `token` confines each request to its own session.

Agent side (INTERNAL): list active sessions and post a reply (a plain Message — no email).
"""

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from typing import Dict, Any

from fullfinity.engine.base import env_ctx, elevate, get_model, UserError, AccessError, MissingError
from fullfinity.engine.controller import Controller, route


async def _session_by_token(token: str):
    session = await get_model("LiveChatSession").filter(token=token).first()
    if not session:
        raise MissingError("Chat session not found.")
    return session


async def _current_contact(request: Request):
    """The logged-in portal user's Contact from the access_token cookie, or None if the request
    is anonymous (or a cross-origin embed where our cookie isn't sent). Lets the widget skip the
    name/email form and tie the chat to the visitor's real identity on our own (first-party) site."""
    from fullfinity.engine.api.auth import validate_access_token
    from fullfinity.engine.valkey import get_valkey

    token = request.cookies.get("access_token")
    if not token or not await validate_access_token(token=token, return_json=False):
        return None
    uid = get_valkey("auth_valkey").get(token)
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
            raise UserError("A widget channel_id is required.")
        with elevate():
            channel = await get_model("LiveChatChannel").filter(id=int(channel_id), active=True).first()
            if not channel:
                raise MissingError("Chat widget not found.")
            session = await get_model("LiveChatSession").start(
                channel,
                visitor_name=(request_body.get("name") or "").strip() or None,
                visitor_email=(request_body.get("email") or "").strip() or None,
            )
            greeting = channel.welcome_message
        return JSONResponse(status_code=201, content={"token": session.token, "greeting": greeting})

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
            raise UserError("A widget channel_id is required.")
        with elevate():
            contact = await _current_contact(request)
            if not contact:
                raise AccessError("You must be signed in to start an identified chat.")
            channel = await get_model("LiveChatChannel").filter(id=int(channel_id), active=True).first()
            if not channel:
                raise MissingError("Chat widget not found.")
            session = await get_model("LiveChatSession").resume_or_start_for_contact(channel, contact)
            greeting = channel.welcome_message
        return JSONResponse(status_code=201, content={"token": session.token, "greeting": greeting})

    @route("/livechat/{token}/message", methods=["POST"], auth="public")
    async def visitor_message(self, request: Request, token: str, request_body: Dict[str, Any]):
        body = (request_body.get("body") or "").strip()
        if not body:
            raise UserError("Empty message.")
        with elevate():
            session = await _session_by_token(token)
            if session.status != "Active":
                raise AccessError("This chat has ended.")
            msg = await session.post_visitor_message(body)
        return JSONResponse(status_code=201, content={"id": msg.id})

    @route("/livechat/{token}/upload", methods=["POST"], auth="public")
    async def visitor_upload(self, request: Request, token: str, request_body: Dict[str, Any]):
        """A visitor file upload (base64 JSON, so it works cookieless cross-origin). Becomes an
        Attachment + Message on the ticket; the agent sees it in the chatter, the visitor in the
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
            msg = await session.post_visitor_attachment(filename, content)
        return JSONResponse(status_code=201, content={"id": msg.id})

    @route("/livechat/{token}/poll", methods=["GET"], auth="public")
    async def visitor_poll(self, request: Request, token: str, after: int = 0):
        with elevate():
            session = await _session_by_token(token)
            await session.touch_seen()  # the poll doubles as the presence heartbeat
            messages = await session.messages_for_visitor(after_id=after)
            status = session.status
        return JSONResponse(content={"messages": messages, "status": status})

    @route("/livechat/{token}/typing", methods=["POST"], auth="public")
    async def visitor_typing(self, request: Request, token: str):
        with elevate():
            session = await _session_by_token(token)
            if session.status == "Active":
                await session.mark_typing()
        return JSONResponse(content={"ok": True})

    @route("/livechat/widget.js", methods=["GET"], auth="public")
    async def widget_js(self, request: Request):
        return Response(content=_WIDGET_JS, media_type="application/javascript")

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
            return Response(content="/* live chat: no published widget */", media_type="application/javascript")
        import json as _json
        js = (
            f"window.__FLC_DB__ = {_json.dumps(db)};\n"
            f"window.__FLC_CHANNEL__ = {channel.id};\n"
            f"window.__FLC_COLOR__ = {_json.dumps(channel.color or '#4f46e5')};\n"
            + _WIDGET_JS
        )
        return Response(content=js, media_type="application/javascript")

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
        """Visitor presence for a ticket's chatter — the agent's ticket polls this to drive
        the avatar's online dot + the 'visitor is typing…' row. Returns is_livechat=false
        for ordinary (non-chat) tickets so the chatter shows nothing."""
        session = (
            await get_model("LiveChatSession")
            .filter(ticket=ticket_id)
            .order_by("created_date DESC")
            .first()
        )
        if not session:
            return JSONResponse(content={"is_livechat": False})
        contact = await session._visitor_contact()
        return JSONResponse(content={
            "is_livechat": True,
            "online": await session.is_online(),
            "typing": await session.is_typing(),
            "status": session.status,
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
_WIDGET_JS = r"""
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

  var token = null, lastId = 0, pollTimer = null, started = false, authed = false, prefill = false;
  // Monochrome paperclip (stroke=currentColor) so the attach control follows the theme text
  // colour instead of a full-colour emoji.
  var CLIP = '<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/></svg>';

  // Accent is a SOLID configurable colour (data-color / __FLC_COLOR__ / indigo default) — NOT
  // --theme-primary, which on some themes resolves to white and made the header/buttons render
  // white-on-white. ON is the readable text colour computed from the accent's luminance, so any
  // accent (light or dark) stays legible.
  var P = script.getAttribute('data-color') || window.__FLC_COLOR__ || '#4f46e5';
  var ON = (function (hex) {
    var c = String(hex).replace('#', '');
    if (c.length === 3) c = c[0]+c[0]+c[1]+c[1]+c[2]+c[2];
    var r = parseInt(c.substr(0,2),16), g = parseInt(c.substr(2,2),16), b = parseInt(c.substr(4,2),16);
    return (0.299*r + 0.587*g + 0.114*b) / 255 > 0.62 ? '#1f2937' : '#ffffff';
  })(P);
  // Surface/background/text stay theme-aware: on a Fullfinity site the --theme-* vars apply
  // (light or dark, per the installed theme); on an external site the fallbacks render light.
  var SURF = 'var(--theme-surface, #ffffff)';
  var BG = 'var(--theme-background, #f6f7f9)';
  var TXT = 'var(--theme-text, #1f2937)';

  var css = ''
    + '.flc-bubble{position:fixed;right:22px;bottom:22px;width:60px;height:60px;border-radius:50%;background:'+P+';color:'+ON+';border:0;cursor:pointer;box-shadow:0 8px 24px rgba(0,0,0,.22);font-size:26px;line-height:60px;z-index:2147483000;transition:transform .15s ease,box-shadow .15s ease;}'
    + '.flc-bubble:hover{transform:translateY(-2px) scale(1.04);box-shadow:0 12px 30px rgba(0,0,0,.28);}'
    + '.flc-panel{position:fixed;right:22px;bottom:96px;width:374px;max-width:calc(100vw - 32px);height:560px;max-height:calc(100vh - 130px);background:'+SURF+';color:'+TXT+';border-radius:18px;box-shadow:0 18px 50px rgba(0,0,0,.25);display:none;flex-direction:column;overflow:hidden;z-index:2147483000;font-family:var(--theme-font,-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif);animation:flc-up .18s ease-out;}'
    + '@keyframes flc-up{from{opacity:0;transform:translateY(14px) scale(.98);}to{opacity:1;transform:none;}}'
    + '.flc-head{background:'+P+';color:'+ON+';padding:16px 18px;display:flex;align-items:center;justify-content:space-between;gap:10px;flex:0 0 auto;}'
    + '.flc-h-title{font-weight:700;font-size:15px;display:flex;align-items:center;gap:8px;}'
    + '.flc-h-sub{font-size:12px;opacity:.82;margin-top:3px;}'
    + '.flc-dot{width:8px;height:8px;border-radius:50%;background:#22c55e;box-shadow:0 0 0 2px rgba(255,255,255,.4);}'
    + '.flc-x{background:transparent;border:0;color:'+ON+';opacity:.85;cursor:pointer;font-size:22px;line-height:1;padding:0 4px;}'
    + '.flc-x:hover{opacity:1;}'
    + '.flc-body{flex:1;overflow-y:auto;padding:16px;background:'+BG+';display:flex;flex-direction:column;gap:8px;}'
    + '.flc-body::-webkit-scrollbar{width:8px;}.flc-body::-webkit-scrollbar-thumb{background:rgba(0,0,0,.15);border-radius:8px;}'
    + '.flc-row{display:flex;align-items:flex-end;gap:8px;}'
    + '.flc-row.me{justify-content:flex-end;}'
    + '.flc-av{width:28px;height:28px;border-radius:50%;background:'+P+';color:'+ON+';font-size:10px;font-weight:700;display:flex;align-items:center;justify-content:center;flex:0 0 auto;}'
    + '.flc-msg{max-width:78%;padding:9px 13px;border-radius:16px;font-size:14px;line-height:1.45;word-wrap:break-word;white-space:pre-wrap;}'
    + '.flc-them{background:'+SURF+';color:'+TXT+';border:1px solid rgba(0,0,0,.08);border-bottom-left-radius:5px;}'
    + '.flc-me{background:'+P+';color:'+ON+';border-bottom-right-radius:5px;}'
    + '.flc-foot{display:flex;align-items:center;gap:8px;padding:12px;border-top:1px solid rgba(0,0,0,.08);background:'+SURF+';flex:0 0 auto;}'
    + '.flc-foot input{flex:1;border:1px solid rgba(0,0,0,.12);border-radius:12px;padding:11px 13px;font-size:14px;outline:none;background:'+BG+';color:'+TXT+';}'
    + '.flc-foot input:focus{border-color:'+P+';}'
    + '.flc-send{width:42px;height:42px;flex:0 0 auto;border:0;border-radius:12px;background:'+P+';color:'+ON+';cursor:pointer;font-size:17px;display:flex;align-items:center;justify-content:center;}'
    + '.flc-attach{flex:0 0 auto;width:38px;height:38px;border-radius:12px;display:flex;align-items:center;justify-content:center;cursor:pointer;color:'+TXT+';opacity:.55;font-size:18px;}'
    + '.flc-attach:hover{opacity:1;}'
    + '.flc-att-img{max-width:200px;max-height:220px;border-radius:10px;margin-top:4px;cursor:pointer;display:block;object-fit:cover;}'
    + '.flc-att-file{display:inline-flex;align-items:center;gap:5px;margin-top:4px;font-size:13px;font-weight:600;text-decoration:none;color:inherit;}'
    + '.flc-att-file:hover{text-decoration:underline;}'
    + '.flc-pre{flex:1;display:flex;flex-direction:column;justify-content:center;gap:10px;padding:26px 22px;text-align:center;}'
    + '.flc-pre-icon{width:56px;height:56px;border-radius:50%;background:'+P+';color:'+ON+';font-size:26px;line-height:56px;margin:0 auto 4px;}'
    + '.flc-pre h3{margin:0;font-size:18px;color:'+TXT+';}'
    + '.flc-pre p{margin:0 0 6px;font-size:13px;opacity:.7;color:'+TXT+';}'
    + '.flc-pre input{width:100%;box-sizing:border-box;padding:11px 13px;border:1px solid rgba(0,0,0,.12);border-radius:12px;font-size:14px;background:'+BG+';color:'+TXT+';outline:none;}'
    + '.flc-pre input:focus{border-color:'+P+';}'
    + '.flc-go{width:100%;margin-top:4px;padding:12px;border:0;border-radius:12px;background:'+P+';color:'+ON+';font-weight:600;font-size:14px;cursor:pointer;}';
  var style = document.createElement('style'); style.textContent = css; document.head.appendChild(style);

  var bubble = document.createElement('button'); bubble.className = 'flc-bubble'; bubble.innerHTML = '💬';
  var panel = document.createElement('div'); panel.className = 'flc-panel';
  panel.innerHTML =
      '<div class="flc-head"><div><div class="flc-h-title"><span class="flc-dot"></span>Chat with us</div><div class="flc-h-sub">We typically reply in a few minutes</div></div><button class="flc-x" id="flc-x" aria-label="Close">×</button></div>'
    + '<div class="flc-pre" id="flc-pre"><div class="flc-pre-icon">💬</div><h3>Hi there 👋</h3><p>Tell us a bit about you to get started.</p><input id="flc-name" placeholder="Your name"><input id="flc-email" type="email" placeholder="Email (optional)"><button class="flc-go" id="flc-go">Start chat</button></div>'
    + '<div class="flc-body" id="flc-body" style="display:none"></div>'
    + '<div class="flc-foot" id="flc-foot" style="display:none"><label class="flc-attach" id="flc-attach" title="Attach a file">' + CLIP + '<input type="file" id="flc-file" style="display:none"></label><input id="flc-input" placeholder="Type a message…"><button class="flc-send" id="flc-send">➤</button></div>';
  document.body.appendChild(bubble); document.body.appendChild(panel);

  // Persist the session token per widget so a reload / revisit CONTINUES the same
  // conversation (and ticket) instead of starting a new one each time.
  var storeKey = 'flc_token_' + channelId;
  function initials(name) {
    return (name || 'S').trim().split(/\s+/).map(function (w) { return w.charAt(0); }).slice(0, 2).join('').toUpperCase();
  }
  function add(m, mine) {
    var b = document.getElementById('flc-body');
    var row = document.createElement('div'); row.className = 'flc-row' + (mine ? ' me' : '');
    if (!mine) {
      var av = document.createElement('div'); av.className = 'flc-av'; av.textContent = initials(m.author_name); row.appendChild(av);
    }
    var d = document.createElement('div'); d.className = 'flc-msg ' + (mine ? 'flc-me' : 'flc-them');
    if (m.body) { var t = document.createElement('div'); t.textContent = m.body; d.appendChild(t); }
    (m.attachments || []).forEach(function (a) {
      if (a.is_image) {
        var img = document.createElement('img'); img.className = 'flc-att-img'; img.src = origin + a.url; img.alt = a.name || '';
        img.onclick = function () { window.open(origin + a.url, '_blank'); };
        d.appendChild(img);
      } else {
        var link = document.createElement('a'); link.className = 'flc-att-file'; link.href = origin + a.url; link.target = '_blank';
        link.innerHTML = CLIP; link.appendChild(document.createTextNode(' ' + (a.name || 'file'))); d.appendChild(link);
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
  // Known visitor (logged-in OR host-asserted): greet by name and drop the name/email fields.
  function personalize(name) {
    var n = document.getElementById('flc-name'); if (n) n.style.display = 'none';
    var e = document.getElementById('flc-email'); if (e) e.style.display = 'none';
    var pre = document.getElementById('flc-pre');
    var first = (name || '').trim().split(/\s+/)[0] || 'there';
    var h3 = pre.querySelector('h3'); if (h3) h3.textContent = 'Hi ' + first + ' 👋';
    var p = pre.querySelector('p'); if (p) p.textContent = 'Start a conversation with our team.';
  }
  function endSession(reset) {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    try { localStorage.removeItem(storeKey); } catch (e) {}
    token = null; lastId = 0;
    if (reset) {
      document.getElementById('flc-body').innerHTML = '';
      document.getElementById('flc-body').style.display = 'none';
      document.getElementById('flc-foot').style.display = 'none';
      document.getElementById('flc-pre').style.display = 'flex';
    }
  }
  function poll() {
    if (!token) return;
    api('/livechat/' + token + '/poll?after=' + lastId).then(function (d) {
      if (!d || d.status === undefined) { endSession(true); return; } // stale/invalid token → fresh start
      (d.messages || []).forEach(function (m) { if (m.id > lastId) lastId = m.id; add(m, !m.is_agent); });
      if (d.status === 'Closed') { if (pollTimer) { clearInterval(pollTimer); pollTimer = null; } try { localStorage.removeItem(storeKey); } catch (e) {} }
    }).catch(function () {});
  }
  function openConversation(greeting) {
    document.getElementById('flc-pre').style.display = 'none';
    document.getElementById('flc-body').style.display = 'flex';
    document.getElementById('flc-foot').style.display = 'flex';
    started = true;
    if (greeting) add({ body: greeting, author_name: 'Support' }, false);
    poll(); // loads any existing history (after=0) on resume, then continues live
    if (!pollTimer) pollTimer = setInterval(poll, 3000);
  }
  function toggle(open) { panel.style.display = open ? 'flex' : 'none'; }
  bubble.onclick = function () { toggle(panel.style.display !== 'flex'); };
  document.getElementById('flc-x').onclick = function () { toggle(false); };
  function onStarted(d) {
    token = d.token; try { localStorage.setItem(storeKey, token); } catch (e) {} openConversation(d.greeting);
  }
  document.getElementById('flc-go').onclick = function () {
    // Lazy create: the ticket is opened only now (on engagement), never on pageview.
    if (authed) {
      authFetch('/livechat/start_authenticated', { method: 'POST', body: JSON.stringify({ channel_id: channelId }) }).then(onStarted);
    } else {
      // prefill -> the host-asserted identity; otherwise whatever the visitor typed.
      var name = prefill ? preName : document.getElementById('flc-name').value;
      var email = prefill ? preEmail : document.getElementById('flc-email').value;
      api('/livechat/start', { method: 'POST', body: JSON.stringify({ channel_id: channelId, name: name, email: email }) }).then(onStarted);
    }
  };

  function anonResume() {
    // 1. This browser already has a conversation? Resume it.
    var saved = null;
    try { saved = localStorage.getItem(storeKey); } catch (e) {}
    if (saved) { token = saved; openConversation(null); return; }
    // 2. Host site asserted an identity (e.g. a logged-in WordPress user)? Skip the form; the
    //    ticket is created lazily on Start. Unverified, so no cross-device resume.
    if (preEmail || preName) { prefill = true; personalize(preName); return; }
    // 3. Plain anonymous: the default name/email form stays.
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
  function send() {
    var i = document.getElementById('flc-input'); var v = i.value.trim(); if (!v || !token) return;
    i.value = ''; add({ body: v }, true);
    api('/livechat/' + token + '/message', { method: 'POST', body: JSON.stringify({ body: v }) })
      .then(function (d) { if (d.id > lastId) lastId = d.id; });
  }
  document.getElementById('flc-send').onclick = send;
  // Attachments: read the file as base64 and post it; the new message (with the attachment URL)
  // comes back on the next poll, so we don't need to render it optimistically.
  document.getElementById('flc-file').onchange = function (e) {
    var f = e.target.files && e.target.files[0]; e.target.value = '';
    if (!f || !token) return;
    if (f.size > 10 * 1024 * 1024) { add({ body: 'That file is too large (max 10 MB).', author_name: 'Support' }, false); return; }
    var reader = new FileReader();
    reader.onload = function () {
      var b64 = String(reader.result).split(',')[1] || '';
      api('/livechat/' + token + '/upload', { method: 'POST', body: JSON.stringify({ filename: f.name, content: b64 }) })
        .then(function () { poll(); }).catch(function () {});
    };
    reader.readAsDataURL(f);
  };
  var typingSentAt = 0;
  function reportTyping() {
    if (!token) return;
    var now = Date.now();
    if (now - typingSentAt < 2500) return; // throttle
    typingSentAt = now;
    api('/livechat/' + token + '/typing', { method: 'POST', body: '{}' }).catch(function () {});
  }
  document.getElementById('flc-input').addEventListener('input', reportTyping);
  document.getElementById('flc-input').addEventListener('keydown', function (e) { if (e.key === 'Enter') send(); });
})();
"""
