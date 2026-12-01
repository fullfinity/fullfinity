# SPDX-License-Identifier: Apache-2.0
"""Chat routes — a thin Controller over the `Channel`/`ChannelMember`/`Message` model
methods (see `modules/core/models/collaborate.py`).

Transport split: chat messages are POSTed over **HTTP** (durable, reuses `Message.create`),
and the WebSocket is **push-only**. Every push is sent AFTER the transaction commits, so a
client that reacts to one by re-reading (its channel list, a thread) reads the new state —
and a write that rolls back is never announced. A dropped frame never loses a message; a
reconnect re-fetches history.

Reading a channel is the record rule's question (Public, or one you are in) plus one more:
a workspace administrator bypasses record rules, but a Private channel or a direct message
is still not theirs to read — `_require_access` asks membership explicitly.
"""

import base64
from collections import defaultdict

from fastapi import Request, UploadFile, File as FastAPIFile
from fastapi.responses import JSONResponse
from typing import Dict, Any, List

from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from fullfinity.engine.utils import text_preview
from fullfinity.engine import text_search


def _image_url(image_value):
    """A `File` field stores an attachment id; an authenticated internal user can view it
    at `/filestore/view/<id>` (the route checks parent-record access). Returns None when
    there's no image so the frontend falls back to an initials avatar."""
    if not image_value:
        return None
    return f"/filestore/view/{image_value}"


def _iso(value):
    return value.isoformat() if value else None


async def _current_user():
    """The authenticated internal user driving the request."""
    env = env_ctx.get()
    user = env.user
    if not user:
        raise AccessError(t("Sign in to use chat."))
    return user


async def _get_channel(channel_id: int):
    channel = await get_model("Channel").filter(id=channel_id).first()
    if not channel:
        raise MissingError(t("That conversation no longer exists."))
    return channel


async def _require_access(channel, user):
    """Public channels are readable by any internal user; Private/Direct require membership.
    Never serve a private conversation to someone who merely holds a socket."""
    if channel.kind == "Public":
        return
    if not await channel.is_member(user):
        raise AccessError(t("You are not a member of this conversation."))


async def _require_member(channel, user):
    if not await channel.is_member(user):
        raise AccessError(t("Join this channel first."))


async def _channel_message(channel, message_id) -> Any:
    """A message of THIS channel, or MissingError — never one from another conversation."""
    msg = await get_model("Message").filter(id=int(message_id), channel=channel.id).first()
    if not msg:
        raise MissingError(t("That message no longer exists."))
    return msg


def _after_commit(fn):
    env = env_ctx.get()
    if env is not None:
        env.after_commit(fn)


def _push_channel(channel_id: int, payload: dict):
    """Fan a payload out to the channel's members once the write is durable."""

    async def _send():
        from fullfinity.engine.websocket import notify_channel

        await notify_channel(channel_id, payload)

    _after_commit(_send)


# ---- serialization -------------------------------------------------------------------------


async def _serialize_messages(messages) -> List[Dict[str, Any]]:
    """Chat messages as the client draws them — authors, files, reactions and (for a
    thread's first message) its reply count — in a fixed number of queries for the page."""
    messages = list(messages)
    if not messages:
        return []
    ids = [m.id for m in messages]
    env = env_ctx.get()

    author_ids = {m.author_id for m in messages if m.author_id}
    authors = {}
    if author_ids:
        for contact in await get_model("Contact").filter(id__in=list(author_ids)).all():
            authors[contact.id] = contact

    files = defaultdict(list)
    links = await get_model("FkMessageAttachment").filter(message__in=ids).all()
    if links:
        attachments = {
            a.id: a for a in await get_model("Attachment").filter(id__in=[l.attachment_id for l in links]).all()
        }
        for link in links:
            a = attachments.get(link.attachment_id)
            if a:
                files[link.message_id].append(
                    {"id": a.id, "name": a.name, "mimetype": a.mimetype, "size": a.file_size,
                     "url": f"/filestore/view/{a.id}"}
                )

    reactions = defaultdict(dict)
    reactor_ids = set()
    rows = await get_model("MessageReaction").filter(message__in=ids).order_by("id ASC").all()
    for r in rows:
        reactor_ids.add(r.user_id)
    names = {}
    if reactor_ids:
        with elevate():
            for u in await get_model("User").filter(id__in=list(reactor_ids)).with_fields("id", "name").all():
                names[u.id] = u.name
    for r in rows:
        entry = reactions[r.message_id].setdefault(r.emoji, {"emoji": r.emoji, "user_ids": [], "names": []})
        entry["user_ids"].append(r.user_id)
        entry["names"].append(names.get(r.user_id) or "")

    roots = [m.id for m in messages if not m.parent_id]
    replies = {}
    if roots:
        for row in await (
            get_model("Message").filter(parent__in=roots).order_by()
            .annotate(n=Count("id"), last=Max("created_date")).group_by("parent__id").all()
        ):
            replies[row.get("parent__id")] = (int(row.get("n") or 0), row.get("last"))

    out = []
    for m in messages:
        author = authors.get(m.author_id)
        deleted = bool(m.deleted_at)
        reply_count, last_reply = replies.get(m.id, (0, None))
        out.append({
            "id": m.id,
            "content": "" if deleted else m.content,
            "message_type": m.message_type,
            "channel_id": m.channel_id,
            "parent_id": m.parent_id,
            "author_id": author.id if author else None,
            "author_name": author.name if author else (m.from_email or t("Unknown")),
            "author_image": _image_url(author.image) if author else None,
            "created_date": _iso(m.created_date),
            "edited_at": _iso(m.edited_at),
            "deleted": deleted,
            "attachments": [] if deleted else files.get(m.id, []),
            "reactions": [] if deleted else list(reactions.get(m.id, {}).values()),
            "reply_count": reply_count,
            "last_reply_at": _iso(last_reply),
        })
    return out


async def _serialize_message(msg) -> Dict[str, Any]:
    return (await _serialize_messages([msg]))[0]


async def _serialize_channels(channels, user, with_preview=False) -> List[Dict[str, Any]]:
    """The conversation list, in a fixed number of queries however many channels it holds:
    one each for memberships, member counts, direct-message peers, unread counts, mentions
    and the last messages."""
    channels = list(channels)
    if not channels:
        return []
    ids = [c.id for c in channels]
    Member, Message = get_model("ChannelMember"), get_model("Message")

    mine = {m.channel_id: m for m in await Member.filter(user=user.id, channel__in=ids).all()}

    counts = {}
    for row in await Member.filter(channel__in=ids).order_by().annotate(n=Count("id")).group_by("channel__id").all():
        counts[row.get("channel__id")] = int(row.get("n") or 0)

    dm_ids = [c.id for c in channels if c.kind == "Direct"]
    peers = defaultdict(list)
    if dm_ids:
        with elevate():
            for m in await Member.filter(channel__in=dm_ids).prefetch_related("user").all():
                if m.user and m.user.id != user.id:
                    peers[m.channel_id].append(m.user)

    # Unread = top-level messages past my marker, per channel — one grouped query over an
    # OR of "this channel past this marker".
    unread_q = None
    for cid in ids:
        member = mine.get(cid)
        clause = Q(channel=cid)
        if member and member.last_read_message_id:
            clause = clause & Q(id__gt=member.last_read_message_id)
        unread_q = clause if unread_q is None else unread_q | clause
    unread = {}
    if mine:
        for row in await (
            Message.filter(Q(parent__isnull=True) & unread_q).order_by()
            .annotate(n=Count("id")).group_by("channel__id").all()
        ):
            unread[row.get("channel__id")] = int(row.get("n") or 0)

    # One question for the whole list: whether an installed app provides video calls.
    calls = await get_model("Channel").calls_available(user)

    mentions = {}
    await user.fetch_related("contact")
    if user.contact:
        for row in await (
            get_model("FkMessageNotifiedContact")
            .filter(contact=user.contact.id, read=False, message__channel__in=ids).order_by()
            .annotate(n=Count("id")).group_by("message__channel__id").all()
        ):
            mentions[row.get("message__channel__id")] = int(row.get("n") or 0)

    previews = {}
    if with_preview:
        last_ids = [
            row.get("last_id") for row in await (
                Message.filter(channel__in=ids, parent__isnull=True).order_by()
                .annotate(last_id=Max("id")).group_by("channel__id").all()
            ) if row.get("last_id")
        ]
        if last_ids:
            for msg in await Message.filter(id__in=last_ids).prefetch_related("author").all():
                text = "" if msg.deleted_at else text_preview(msg.content or "")
                previews[msg.channel_id] = {
                    "author_name": msg.author.name if msg.author else (msg.from_email or ""),
                    "snippet": (text[:80] + "…") if len(text) > 80 else text,
                }

    out = []
    for channel in channels:
        member = mine.get(channel.id)
        others = peers.get(channel.id, [])
        # A Direct channel has no name/avatar of its own — it borrows the other member's.
        # `peer_user_id` drives the presence dot. A DM with nobody else in it is your notes.
        if channel.kind == "Direct":
            if others:
                name = summarize_list([u.name for u in others])
                image = _image_url(others[0].image) if len(others) == 1 else None
                peer = others[0].id if len(others) == 1 else None
            else:
                name, image, peer = t("{name} (you)", name=user.name), _image_url(user.image), user.id
        else:
            name, image, peer = (channel.name or t("Untitled")), None, None
        data = {
            "id": channel.id,
            "name": name,
            "image": image,
            "kind": channel.kind,
            "description": channel.description,
            "is_archived": channel.is_archived,
            "auto_join": channel.auto_join,
            "owner_id": channel.owner_id,
            "can_manage": bool(channel.owner_id == user.id or await channel.can_manage()),
            "last_message_at": _iso(channel.last_message_at),
            "is_member": member is not None,
            "can_call": bool(calls and member is not None and not channel.is_archived),
            "muted": bool(member and member.is_muted),
            "unread_count": unread.get(channel.id, 0) if member else 0,
            "mention_count": mentions.get(channel.id, 0),
            "last_read_message_id": member.last_read_message_id if member else None,
            "member_count": counts.get(channel.id, 0),
            "peer_user_id": peer,
        }
        if with_preview:
            data["last_message"] = previews.get(channel.id)
        out.append(data)
    return out


async def _serialize_channel(channel, user) -> Dict[str, Any]:
    return (await _serialize_channels([channel], user, with_preview=True))[0]


async def _search_chat_messages(user, term: str, limit: int) -> list:
    """Chat messages containing every word of `term` in channels the user can read."""
    Member = get_model("ChannelMember")
    mine = list(await Member.filter(user=user.id).values_list("channel", flat=True).all())
    scope = Q(channel__kind="Public") & Q(channel__is_archived=False)
    if mine:
        scope = scope | Q(channel__in=mine)
    messages = await (
        get_model("Message")
        .filter(Q(channel__isnull=False) & Q(deleted_at__isnull=True) & Q(content__search=term) & scope)
        .order_by("id DESC").limit(limit).all()
    )
    if not messages:
        return []
    channels = {
        c.id: c for c in await get_model("Channel").filter(id__in=list({m.channel_id for m in messages})).all()
    }
    summaries = {c["id"]: c for c in await _serialize_channels(list(channels.values()), user)}
    out = []
    for row in await _serialize_messages(messages):
        channel = summaries.get(row["channel_id"])
        if channel is None:
            continue
        row["kind"] = "chat"
        row["channel"] = {k: channel[k] for k in ("id", "name", "kind", "is_member", "image")}
        row["snippet"] = text_preview(row["content"] or "")[:200]
        out.append(row)
    return out


class ChatController(Controller):
    _name = "chat"

    # ---- read ----------------------------------------------------------------

    @route("/api/chat/me", methods=["GET"], auth="internal")
    async def whoami(self, request: Request):
        """The current user's chat identity — `contact_id` lets the client tell its own
        messages apart (own-message styling), since message authors are Contacts."""
        user = await _current_user()
        await user.fetch_related("contact")
        return {
            "user_id": user.id,
            "name": user.name,
            "contact_id": user.contact.id if user.contact else None,
            "image": _image_url(user.contact.image) if user.contact else None,
        }

    @route("/api/chat/presence", methods=["GET"], auth="internal")
    async def presence(self, request: Request):
        """User ids currently online in this workspace. Seeds the client's presence map on
        connect so avatar dots are correct immediately, before any live presence frame
        arrives; thereafter the map is kept live by pushed `presence` events."""
        await _current_user()
        from fullfinity.engine.websocket import online_user_ids

        return {"online": await online_user_ids(env_ctx.get().db_name)}

    @route("/api/chat/channels", methods=["GET"], auth="internal")
    async def list_channels(self, request: Request):
        """My channels (joined) + unread counts + last-message preview, most-recent first."""
        user = await _current_user()
        Member = get_model("ChannelMember")
        channel_ids = await Member.filter(user=user.id).values_list("channel", flat=True).all()
        if not channel_ids:
            return []
        channels = await get_model("Channel").filter(id__in=list(channel_ids), is_archived=False).all()
        channels = sorted(
            channels, key=lambda c: (c.last_message_at is not None, c.last_message_at), reverse=True
        )
        return await _serialize_channels(channels, user, with_preview=True)

    @route("/api/chat/channels/browse", methods=["GET"], auth="internal")
    async def browse_channels(self, request: Request):
        """Public channels the user has not yet joined (for the channel browser)."""
        user = await _current_user()
        Member = get_model("ChannelMember")
        joined_ids = await Member.filter(user=user.id).values_list("channel", flat=True).all()
        q = Q(kind="Public") & Q(is_archived=False)
        if joined_ids:
            q = q & ~Q(id__in=list(joined_ids))
        channels = await get_model("Channel").filter(q).order_by("name ASC").all()
        return await _serialize_channels(channels, user)

    @route("/api/chat/channels/{channel_id}", methods=["GET"], auth="internal")
    async def get_channel(self, request: Request, channel_id: int):
        """One conversation — including a Public one you have not joined, to preview it."""
        user = await _current_user()
        channel = await _get_channel(channel_id)
        await _require_access(channel, user)
        return await _serialize_channel(channel, user)

    @route("/api/chat/channels/{channel_id}/history", methods=["GET"], auth="internal")
    async def channel_history(self, request: Request, channel_id: int, limit: int = 50, before_id: int = None):
        user = await _current_user()
        channel = await _get_channel(channel_id)
        await _require_access(channel, user)
        messages = await channel.history(limit=max(1, min(int(limit), 200)), before_id=before_id)
        return await _serialize_messages(messages)

    @route("/api/chat/channels/{channel_id}/threads/{message_id}", methods=["GET"], auth="internal")
    async def thread(self, request: Request, channel_id: int, message_id: int):
        """A thread: its first message and every reply, oldest first."""
        user = await _current_user()
        channel = await _get_channel(channel_id)
        await _require_access(channel, user)
        root = await _channel_message(channel, message_id)
        if root.parent_id:
            root = await _channel_message(channel, root.parent_id)
        return {
            "root": await _serialize_message(root),
            "replies": await _serialize_messages(await channel.thread(root)),
        }

    @route("/api/chat/search", methods=["GET"], auth="internal")
    async def search(self, request: Request, q: str = "", limit: int = 30):
        """Messages containing every word of `q` (each as a word prefix: "deliv tru" finds
        "Delivery truck"), newest first, from every conversation the user can read: their own
        channels and DMs, Public channels, and the conversations on records they can open.

        A chat hit is one row per message (`kind: "chat"`), opened at that message. A record
        hit is one row per record (`kind: "record"`) — its newest matching message — and opens
        that record's conversation. Both are answered from the full-text index on
        `Message.content`, never by reading every message."""
        user = await _current_user()
        term = (q or "").strip()
        if len(term) < 2 or not text_search.words(term):
            return []
        limit = max(1, min(int(limit), 100))
        from fullfinity.modules.core.routes.activity_stream import search_record_conversations

        chat_rows = await _search_chat_messages(user, term, limit)
        record_rows = await search_record_conversations(term, limit)
        return sorted(chat_rows + record_rows, key=lambda r: r["id"], reverse=True)[:limit]

    # ---- create / membership -------------------------------------------------

    @route("/api/chat/dm", methods=["POST"], auth="internal")
    async def create_dm(self, request: Request, request_body: Dict[str, Any]):
        """Idempotent: a given pair of users always maps to one Direct channel; choosing
        yourself opens your own notes."""
        user = await _current_user()
        other_id = request_body.get("user_id")
        if not other_id:
            raise UserError(t("Choose someone to start a direct message with."))
        with elevate():
            other = await get_model("User").filter(id=int(other_id)).first()
        if not other:
            raise MissingError(t("That person no longer has an account."))
        channel = await get_model("Channel").get_or_create_dm(user, other)
        return await _serialize_channel(channel, user)

    @route("/api/chat/channels", methods=["POST"], auth="internal")
    async def create_channel(self, request: Request, request_body: Dict[str, Any]):
        user = await _current_user()
        name = (request_body.get("name") or "").strip()
        if not name:
            raise UserError(t("A channel name is required."))
        kind = request_body.get("kind", "Public")
        if kind not in ("Public", "Private"):
            raise UserError(t("A channel is Public or Private."))
        Channel = get_model("Channel")
        channel = (await Channel.create(
            name=name,
            kind=kind,
            description=(request_body.get("description") or "").strip() or None,
            created_by=user.id,
        ))[0]
        # The creator first, so they are the channel's longest-standing member.
        await get_model("ChannelMember").create(channel=channel.id, user=user.id)
        invited = [int(uid) for uid in request_body.get("member_ids") or [] if int(uid) != user.id]
        if invited:
            await channel.add_members(invited)
        return await _serialize_channel(channel, user)

    @route("/api/chat/channels/{channel_id}", methods=["PATCH"], auth="internal")
    async def update_channel(self, request: Request, channel_id: int, request_body: Dict[str, Any]):
        """Rename or describe a channel (any member), or archive / restore it (`archived`)
        and make everyone a member (`auto_join`) — those two the owner or an administrator."""
        user = await _current_user()
        channel = await _get_channel(channel_id)
        if channel.kind == "Direct":
            raise UserError(t("A direct message has no settings to change."))
        await _require_member(channel, user)
        vals = {}
        if "name" in request_body:
            name = (request_body.get("name") or "").strip()
            if not name:
                raise UserError(t("A channel name is required."))
            vals["name"] = name
        if "description" in request_body:
            vals["description"] = (request_body.get("description") or "").strip() or None
        if "archived" in request_body:
            vals["is_archived"] = bool(request_body.get("archived"))
        if "auto_join" in request_body:
            if channel.kind != "Public":
                raise UserError(t("Only a public channel can include everyone."))
            vals["auto_join"] = bool(request_body.get("auto_join"))
        if vals:
            await channel.update(**vals)
            _push_channel(channel.id, {"event": "channel_updated", "channel_id": channel.id})
        return await _serialize_channel(channel, user)

    @route("/api/chat/channels/{channel_id}/join", methods=["POST"], auth="internal")
    async def join_channel(self, request: Request, channel_id: int):
        user = await _current_user()
        channel = await _get_channel(channel_id)
        if channel.kind != "Public":
            raise AccessError(t("Only public channels can be joined directly."))
        if channel.is_archived:
            raise UserError(t("This channel is archived."))
        Member = get_model("ChannelMember")
        if not await channel.is_member(user):
            await Member.create(channel=channel.id, user=user.id)
        return await _serialize_channel(channel, user)

    @route("/api/chat/channels/{channel_id}/leave", methods=["POST"], auth="internal")
    async def leave_channel(self, request: Request, channel_id: int):
        user = await _current_user()
        channel = await _get_channel(channel_id)
        if channel.kind == "Direct":
            raise UserError(t("A direct message can't be left — mute it instead."))
        await channel.leave(user)
        return JSONResponse(status_code=200, content={"left": channel_id})

    @route("/api/chat/channels/{channel_id}/mute", methods=["POST"], auth="internal")
    async def mute_channel(self, request: Request, channel_id: int, request_body: Dict[str, Any]):
        """Mute or unmute a conversation for me (`muted`)."""
        user = await _current_user()
        channel = await _get_channel(channel_id)
        member = await get_model("ChannelMember").filter(channel=channel.id, user=user.id).first()
        if not member:
            raise AccessError(t("Join this channel first."))
        await member.update(is_muted=bool(request_body.get("muted", True)))
        return await _serialize_channel(channel, user)

    # ---- members -------------------------------------------------------------

    @route("/api/chat/channels/{channel_id}/members", methods=["GET"], auth="internal")
    async def list_members(self, request: Request, channel_id: int):
        """The people in a channel (for the members panel), the owner first."""
        user = await _current_user()
        channel = await _get_channel(channel_id)
        await _require_access(channel, user)
        with elevate():
            members = await get_model("ChannelMember").filter(channel=channel.id).prefetch_related("user").all()
        rows = [
            {"id": m.user.id, "name": m.user.name, "image": _image_url(m.user.image),
             "is_owner": m.user.id == channel.owner_id}
            for m in members if m.user
        ]
        rows.sort(key=lambda r: (not r["is_owner"], (r["name"] or "").lower()))
        return rows

    @route("/api/chat/channels/{channel_id}/members", methods=["POST"], auth="internal")
    async def add_members(self, request: Request, channel_id: int, request_body: Dict[str, Any]):
        """Add colleagues to a channel. Only a current member may invite, and Direct
        conversations are fixed (start a channel to add a third person)."""
        user = await _current_user()
        channel = await _get_channel(channel_id)
        await _require_member(channel, user)
        try:
            user_ids = [int(uid) for uid in request_body.get("user_ids", [])]
        except (TypeError, ValueError):
            raise UserError(t("Choose people to add."))
        await channel.add_members(user_ids)
        return await _serialize_channel(channel, user)

    @route("/api/chat/channels/{channel_id}/members/{member_id}", methods=["DELETE"], auth="internal")
    async def remove_member(self, request: Request, channel_id: int, member_id: int):
        """Remove someone from a channel — the owner's or an administrator's call."""
        user = await _current_user()
        channel = await _get_channel(channel_id)
        await _require_member(channel, user)
        await channel.remove_member(int(member_id))
        return await _serialize_channel(channel, user)

    # ---- post / read ---------------------------------------------------------

    @route("/api/chat/channels/{channel_id}/read", methods=["POST"], auth="internal")
    async def mark_read(self, request: Request, channel_id: int, request_body: Dict[str, Any] = None):
        user = await _current_user()
        channel = await _get_channel(channel_id)
        await _require_access(channel, user)
        message = None
        message_id = (request_body or {}).get("message_id")
        if message_id:
            message = await _channel_message(channel, message_id)
        await channel.mark_read(user, message=message)
        return JSONResponse(status_code=200, content={"channel_id": channel_id})

    @route("/api/chat/channels/{channel_id}/upload", methods=["POST"], auth="internal")
    async def upload(self, request: Request, channel_id: int, file: UploadFile = FastAPIFile(...)):
        """Upload a file to attach to the next message in this channel. Filed on the
        channel, so only people who can read the channel can open it."""
        user = await _current_user()
        channel = await _get_channel(channel_id)
        await _require_member(channel, user)
        content = await file.read()
        await file.close()
        Attachment = get_model("Attachment")
        attachment_id = await Attachment.create_from_file(
            file_content=base64.b64encode(content).decode("utf-8"),
            filename=file.filename,
            model="Channel",
            record=channel.id,
        )
        if not attachment_id:
            raise UserError(t("The file could not be stored."))
        a = await Attachment.filter(id=attachment_id).first()
        return {"id": a.id, "name": a.name, "mimetype": a.mimetype, "size": a.file_size,
                "url": f"/filestore/view/{a.id}"}

    @route("/api/chat/channels/{channel_id}/post", methods=["POST"], auth="internal")
    async def post_message(self, request: Request, channel_id: int, request_body: Dict[str, Any]):
        """Persist over HTTP, then push to members over the WebSocket (push-only)."""
        user = await _current_user()
        channel = await _get_channel(channel_id)
        await _require_access(channel, user)
        content = (request_body.get("content") or "").strip()
        attachment_ids = request_body.get("attachment_ids") or []
        if not content and not attachment_ids:
            raise UserError(t("Cannot post an empty message."))
        parent = None
        parent_id = request_body.get("parent_id")
        if parent_id:
            parent = await _channel_message(channel, parent_id)
        msg = await channel.post(user, content, parent=parent, attachment_ids=attachment_ids)
        payload = await _serialize_message(msg)
        _push_channel(channel.id, {"event": "chat", "channel_id": channel.id, "message": payload})
        if msg.parent_id:
            root = await get_model("Message").filter(id=msg.parent_id).first()
            _push_channel(channel.id, {"event": "chat_update", "channel_id": channel.id,
                                       "message": await _serialize_message(root)})
        return JSONResponse(status_code=201, content=payload)

    @route("/api/chat/channels/{channel_id}/call", methods=["POST"], auth="internal")
    async def start_call(self, request: Request, channel_id: int):
        """Start a video call in this conversation — offered when an installed app provides
        calls (see Channel.calls_available). Returns the posted call message and its link."""
        user = await _current_user()
        channel = await _get_channel(channel_id)
        await _require_member(channel, user)
        if channel.is_archived:
            raise UserError(t("This channel is archived."))
        msg = await channel.start_call(user)
        payload = await _serialize_message(msg)
        _push_channel(channel.id, {"event": "chat", "channel_id": channel.id, "message": payload})
        return payload

    # ---- one message -----------------------------------------------------------

    async def _own_message(self, message_id: int):
        user = await _current_user()
        msg = await get_model("Message").filter(id=int(message_id), channel__isnull=False).first()
        if not msg:
            raise MissingError(t("That message no longer exists."))
        channel = await _get_channel(msg.channel_id)
        await user.fetch_related("contact")
        if not user.contact or msg.author_id != user.contact.id:
            raise AccessError(t("Only the author can change this message."))
        if msg.deleted_at:
            raise UserError(t("This message was deleted."))
        return user, channel, msg

    @route("/api/chat/messages/{message_id}", methods=["PATCH"], auth="internal")
    async def edit_message(self, request: Request, message_id: int, request_body: Dict[str, Any]):
        """Correct your own message."""
        user, channel, msg = await self._own_message(message_id)
        content = (request_body.get("content") or "").strip()
        if not content:
            raise UserError(t("A message can't be empty — delete it instead."))
        if content != msg.content:
            await msg.update(content=content, edited_at=utc_now())
        payload = await _serialize_message(msg)
        _push_channel(channel.id, {"event": "chat_update", "channel_id": channel.id, "message": payload})
        return payload

    @route("/api/chat/messages/{message_id}", methods=["DELETE"], auth="internal")
    async def delete_message(self, request: Request, message_id: int):
        """Delete your own message. A thread's first message keeps its place as a "deleted"
        placeholder while it has replies — those are other people's words."""
        user, channel, msg = await self._own_message(message_id)
        Message = get_model("Message")
        parent_id = msg.parent_id
        has_replies = not parent_id and await Message.filter(parent=msg.id).count()
        # The files go with the words: they were uploaded to be this message's.
        file_ids = list(
            await get_model("FkMessageAttachment").filter(message=msg.id).values_list("attachment", flat=True).all()
        )
        with elevate():
            if has_replies:
                await msg.update(deleted_at=utc_now(), attachments=[["clear"]])
                await get_model("MessageReaction").filter(message=msg.id).delete()
            else:
                await msg.delete()
            if file_ids:
                await get_model("Attachment").filter(id__in=file_ids, model="Channel").delete()
        if has_replies:
            _push_channel(channel.id, {"event": "chat_update", "channel_id": channel.id,
                                       "message": await _serialize_message(msg)})
        else:
            _push_channel(channel.id, {"event": "chat_delete", "channel_id": channel.id,
                                       "message_id": int(message_id), "parent_id": parent_id})
            if parent_id:
                root = await Message.filter(id=parent_id).first()
                if root:
                    _push_channel(channel.id, {"event": "chat_update", "channel_id": channel.id,
                                               "message": await _serialize_message(root)})
        return {"deleted": int(message_id)}

    @route("/api/chat/messages/{message_id}/reactions", methods=["POST"], auth="internal")
    async def react(self, request: Request, message_id: int, request_body: Dict[str, Any]):
        """Toggle my `emoji` on a message."""
        user = await _current_user()
        msg = await get_model("Message").filter(id=int(message_id), channel__isnull=False).first()
        if not msg or msg.deleted_at:
            raise MissingError(t("That message no longer exists."))
        channel = await _get_channel(msg.channel_id)
        await _require_member(channel, user)
        emoji = (request_body.get("emoji") or "").strip()
        if not emoji or len(emoji) > 32:
            raise UserError(t("Choose an emoji."))
        Reaction = get_model("MessageReaction")
        mine = await Reaction.filter(message=msg.id, user=user.id, emoji=emoji).first()
        if mine:
            await mine.delete()
        else:
            await Reaction.get_or_create(message=msg.id, user=user.id, emoji=emoji)
        payload = await _serialize_message(msg)
        _push_channel(channel.id, {"event": "chat_update", "channel_id": channel.id, "message": payload})
        return payload
