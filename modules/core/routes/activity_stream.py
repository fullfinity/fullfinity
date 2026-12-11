# SPDX-License-Identifier: Apache-2.0
from typing import Optional
from fastapi import Request
from pydantic import BaseModel
from fullfinity.engine.base import *
from datetime import datetime, date, timezone
from fullfinity.engine.Q import Q, Count, Max
from fullfinity.engine.utils import text_preview


def _iso_utc(value):
    """ISO-8601 carrying an explicit UTC offset.

    `created_date` is written as aware UTC but comes back from a `timestamp without time zone`
    column NAIVE, and a naive ISO string is parsed by browsers as LOCAL time. So a message posted
    seconds ago rendered as hours old for every user east of UTC (5h30m for IST). Stamp the offset
    the value already carries. Plain dates pass through untouched — they have no offset to state.
    """
    if value is None:
        return None
    if isinstance(value, datetime) and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()



async def _message_previews(messages):
    """The preview line of each message, keyed by id — one answer for every list that shows one.

    A message's text is its preview; a message that carries only files (a live-chat upload, a
    file posted on its own) has no text, so it is previewed by the files' names. Built from the
    text alone, those rows read "Visitor:" followed by nothing — a conversation that seems to
    say nothing at all. One query for the whole page, and only for the text-less messages.
    """
    previews = {m.id: text_preview(m.content or "") for m in messages if m is not None}
    bare = [mid for mid, text in previews.items() if not text]
    if bare:
        links = await get_model("FkMessageAttachment").filter(message__in=bare).order_by("id ASC").all()
        if links:
            names = {
                a.id: a.name
                for a in await get_model("Attachment").filter(id__in=[l.attachment_id for l in links]).all()
            }
            files = {}
            for link in links:
                if names.get(link.attachment_id):
                    files.setdefault(link.message_id, []).append(names[link.attachment_id])
            for mid, file_names in files.items():
                previews[mid] = summarize_list(file_names)
    return previews


async def _activities_today():
    """The day an activity is "due" against — one answer for the badge count and the list's
    `due` flag, so the two always mark the same activities. The company's day, not the
    server's clock."""
    return await company_today()

class StreamQueryPayload(BaseModel):
    filter_type: Optional[str] = "all"  # all, mentions, following, activities
    limit: Optional[int] = 50
    offset: Optional[int] = 0
    unread_only: Optional[bool] = False  # the popover inbox: only my unread notified messages


class ThreadsQueryPayload(BaseModel):
    # The unified Messages inbox: my unread document collaboration, collapsed into one row per
    # record (model+document) and paginated by recency.
    limit: Optional[int] = 15
    offset: Optional[int] = 0


class MarkReadPayload(BaseModel):
    # One of: a single message, a whole record's messages, or everything.
    message_id: Optional[int] = None
    model: Optional[str] = None
    document: Optional[int] = None
    all: Optional[bool] = False


class RecordMessagesPayload(BaseModel):
    # The record whose chatter messages the form's Messages panel renders. The client sends
    # NO field list — the field set is owned by the backend (see get_record_messages), so it
    # never drifts into the React app and a full-record fallback can't happen.
    model: str
    document: int
    page: Optional[int] = 1
    limit: Optional[int] = 20


# The exact fields the record chatter renders — owned here, on the backend. Kept to what the
# panel shows so the query never has to fall back to full-record hydration (which would walk
# every relation composed onto Message, some ACL-restricted for an internal user).
# `created_date` is listed because the panel RENDERS it (it timestamps every entry, and the
# ordering below is on it) — not left to ride along. An explicit field list narrows the fetch,
# and a stamp the payload doesn't carry does not read as "unknown" on the client: dayjs takes an
# absent date for *now*, which is how the panel came to date every message "a few seconds ago".
# `updated_date` is deliberately not here — a chatter entry is dated by when it was posted, not
# by when its row last moved. author is a Contact, attachments an M2M.
# The chatter and followers panels both draw a 26px round avatar, so the 64px rendition
# covers them at 2x pixel density.
_AVATAR_RENDITION_PX = 64

_CHATTER_MESSAGE_FIELDS = [
    "content",
    # A change entry's structured content — what the panel actually renders for a
    # `Tracking` message, so the captions, values and amounts resolve in the READER's
    # language and punctuation. `content` beside it is the source-language fallback,
    # and the only thing rows written before this field existed carry.
    "tracking_changes",
    "from_email",
    "message_type",
    "created_date",
    # The panel leads with pinned notes and offers the pin control, so it needs the flag
    # for every entry — and the ordering below has to agree with it, or a pinned note
    # sitting on page 6 of a long thread would be "at the top" of a page nobody opens.
    "pinned",
    "author", "author__name", "author__image",
    "attachments", "attachments__name", "attachments__mimetype", "attachments__filepath",
    # A chat draws a file as name + size (the live-chat thread renders a visitor's upload).
    "attachments__file_size",
]


class ModelActivitiesPayload(BaseModel):
    # Every activity across all records of a model, for the List view's activity column
    # (grouped client-side by `record`). The client sends NO field list — owned here.
    model: str


# The fields the List activity column renders — owned here, on the backend. `record` is
# required (the client groups rows by it); activity_type carries the icon/name; the rest
# mirrors the form activity set so quick-complete/reassign have what they need. Explicit so
# the query never falls back to full-record hydration of every relation composed onto Activity.
# `id` and the display-name fields ride along for free; a field the column renders belongs in
# the list (this one dates its rows by `deadline`, so it needs no audit stamp).
_LIST_ACTIVITY_FIELDS = [
    "name",
    "description",
    "deadline",
    # `action_type` rides along so the list can offer the follow-through the type asks for
    # (a file to attach, a meeting to book) instead of naming a task with nowhere to do it.
    "activity_type", "activity_type__icon", "activity_type__name", "activity_type__action_type",
    # The assignee's picture rides along: an activity is listed as a person's to-do, so the
    # drawer leads each row with their avatar rather than a generic glyph.
    "assigned_to", "assigned_to__name", "assigned_to__image",
    "done",
    "done_date",
    "record",
    # Whose activity it is: the record rule lets an internal user reschedule, complete or
    # cancel only their own or one they scheduled, so the list needs both to know which of
    # its per-activity actions to offer rather than offering all of them and failing.
    "created_by",
]


async def record_unread_count(model: str, document: int) -> int:
    """Exact count of MY unread collaboration (non-tracking messages) on ONE record — the
    form's Messages facet badge. Reads the per-recipient FkMessageNotifiedContact junction
    directly, so it is exact regardless of how far the paginated panel has been scrolled.

    Rides along with the record's messages rather than answering a request of its own: it
    is a property of the very thread that request loads, and asking separately meant the
    form opened two connections for one panel — and re-asked whenever the message count
    settled, which is what made the badge fire the same query twice on every open.
    """
    env = env_ctx.get()
    user_id = env.user.id if env.user else env.user_id
    user_row = await get_model("User").filter(id=user_id).values("contact").first()
    contact_id = user_row.get("contact") if user_row else None
    if not contact_id or not model or not document:
        return 0

    # Same two-step the dwell mark-read uses: the record's non-tracking message ids,
    # then a cheap indexed count of my unread junction rows among them.
    msg_ids = await (
        get_model("Message")
        .filter(Q(model=model) & Q(document=document) & Q(message_type__neq="Tracking"))
        .values_list("id", flat=True)
        .all()
    )
    if not msg_ids:
        return 0
    return await (
        get_model("FkMessageNotifiedContact")
        .filter(Q(contact=contact_id) & Q(read=False) & Q(message__in=list(msg_ids)))
        .count()
    )


async def record_messages_payload(model: str, document, page: int = 1, limit: int = 20):
    """A record's chatter page as `{data, count, unread}` — the Form Messages panel.

    Module-level so the form-bundle endpoint composes the same page into its one payload.
    The field set stays server-owned (see the route's docstring): a client that passes no
    field list to the generic query endpoint falls back to full-record hydration of every
    relation composed onto ``Message``, which 403s the whole panel.
    """
    # Validate the model name (get_model raises on an unknown model) — this also guards the
    # filter string below, since the name must resolve to a real registered model.
    get_model(model)
    from fullfinity.engine.api.api import fetch_model_data, get_registry

    filter_str = f'(Q(document={int(document)}) & Q(model__iexact="{model}"))'
    data, count = await fetch_model_data(
        "Message",
        page=page or 1,
        limit=limit or 20,
        filter_str=filter_str,
        # Pinned notes lead the thread, then newest-first as always. The sort is the
        # server's because the panel is paginated: a note pinned last year is only
        # "at the top" if it is on the first page, which client-side reordering of
        # ten rows can never achieve.
        order_by=["pinned DESC", "created_date DESC"],
        model_registry=get_registry("Message"),
        fields=list(_CHATTER_MESSAGE_FIELDS),
        counter=True,
    )
    # Author avatars as ready-to-use URLs. The panel draws them at 26px, so the 64px
    # rendition covers it at 2x — never the source photograph. Sending ids instead
    # made the client ask for a signed URL per distinct author, each one a round trip
    # AFTER this payload had already arrived.
    Attachment = get_model("Attachment")
    authors = [row["author"] for row in data if isinstance(row.get("author"), dict)]
    urls = await Attachment.signed_urls(
        [a.get("image") for a in authors], size=_AVATAR_RENDITION_PX
    )
    for author in authors:
        image_id = Attachment.attachment_id(author.get("image"))
        if image_id:
            author["image_url"] = urls.get(image_id)

    # The panel's own unread badge, from the same request that loads the thread it counts.
    unread = await record_unread_count(model, int(document))
    return {"data": data, "count": count, "unread": unread}


async def record_activities_payload(model: str, document, fields=None):
    """One record's PENDING activities, for the Form's Activities panel.

    The form asks for these through the generic query endpoint with a hand-built filter
    string; owning the filter here lets the bundle carry the panel without a round trip
    of its own.

    `fields` is the caller's list so a bundled panel gets exactly the rows its own request
    would have — a richer default would quietly widen the payload for every form. It is
    only ever a DEFAULT here, never a fallback to none: an omitted list makes the query
    layer hydrate the full record, walking every relation composed onto Activity, which is
    the failure the chatter endpoint already had to fix.
    """
    get_model(model)  # validate (also guards the filter string below)
    from fullfinity.engine.api.api import fetch_model_data, get_registry

    filter_str = (
        f'(Q(record={int(document)}) & Q(model__iexact="{model}") & Q(done=False))'
    )
    data, _ = await fetch_model_data(
        "Activity",
        page=1,
        limit=None,
        filter_str=filter_str,
        model_registry=get_registry("Activity"),
        fields=list(fields or _LIST_ACTIVITY_FIELDS),
    )
    return data


async def get_record_verbose_name(model: str, document: int) -> str:
    """Get display name for a record"""
    if not model or not document:
        return ""
    try:
        Model = get_model(model)
        record = await Model.filter(id=document).first()
        if record:
            if hasattr(record, "name") and record.name:
                return record.name
            if hasattr(record, "display_name") and record.display_name:
                return record.display_name
            return f"{model} #{document}"
    except Exception:
        pass
    return f"{model} #{document}"


# A message nobody wrote — an automatic email the system sent out (a chat transcript mailed to
# the visitor, a reminder) — is a record of what went out, kept on the record it belongs to.
# It is nobody's turn in a conversation, so it has no place in the feed.
#
# Written as the COMPLEMENT, null-safe, because the negation is wrong in SQL: most messages
# have no `direction` at all, and `NOT (author IS NULL AND direction = 'Outbound')` is NULL —
# not true — for an author-less message with no direction, so every note a system process
# wrote without an author silently vanished from the feed.
_NOT_SYSTEM_OUTBOUND = Q(author__isnull=False) | Q(direction__isnull=True) | Q(direction__neq="Outbound")


async def livechat_ticket_ids(ticket_ids) -> set:
    """Which of these helpdesk tickets are live chats. A live-chat ticket opens as a
    conversation, an email ticket as a record — both are HelpdeskTicket, so the model alone
    cannot tell them apart. Empty when the helpdesk is not installed."""
    ids = [i for i in ticket_ids if i]
    if not ids:
        return set()
    try:
        Ticket = get_model("HelpdeskTicket")
    except Exception:
        return set()
    return set(await Ticket.filter(id__in=ids, channel="Chat").values_list("id", flat=True).all())


# How many matching records one search looks through for ones the reader may open. Matches
# are newest first, so this bounds the work on a common word without losing a recent hit.
_SEARCH_RECORD_SCAN = 400


async def search_record_conversations(term: str, limit: int = 20) -> list:
    """Record conversations whose messages contain every word of `term`, newest first.

    One row per RECORD — its newest matching message — shaped like a feed conversation, so
    the client opens it in the same reply panel. Only records this user can OPEN are
    returned: the Message rule admits any record of a model the user may read, but a record
    rule can still hide the record itself (a salesperson's own leads), and a search result
    would otherwise quote a conversation on a record its reader is not allowed to see.

    Served by the full-text index on `Message.content` (`searchable=True`).
    """
    Message = get_model("Message")
    base = (
        Q(channel__isnull=True) & Q(model__isnull=False) & Q(document__isnull=False)
        & Q(content__search=term) & Q(message_type__neq="Tracking") & Q(deleted_at__isnull=True)
        & _NOT_SYSTEM_OUTBOUND
    )
    groups = await (
        Message.filter(base).order_by()
        .annotate(last_id=Max("id"))
        .group_by("model", "document")
        .all()
    )
    groups.sort(key=lambda g: g.get("last_id") or 0, reverse=True)
    groups = groups[:_SEARCH_RECORD_SCAN]

    by_model = {}
    for g in groups:
        by_model.setdefault(g["model"], set()).add(g["document"])
    openable = set()
    for model_name, documents in by_model.items():
        try:
            Model = get_model(model_name)
        except ORMError:
            continue  # the app that owned these messages is no longer installed
        try:
            ids = await Model.filter(id__in=list(documents)).include_archived().values_list("id", flat=True).all()
        except AccessError:
            continue
        openable.update((model_name, i) for i in ids)
    
    page = [g for g in groups if (g["model"], g["document"]) in openable][:limit]
    if not page:
        return []
    last = {
        m.id: m
        for m in await Message.filter(id__in=[g["last_id"] for g in page]).prefetch_related("author").all()
    }
    livechats = await livechat_ticket_ids([g["document"] for g in page if g["model"] == "HelpdeskTicket"])
    previews = await _message_previews(list(last.values()))
    out = []
    for g in page:
        msg = last.get(g["last_id"])
        if msg is None:
            continue
        out.append({
            "kind": "record",
            "key": f"{g['model']}:{g['document']}",
            "id": msg.id,
            "title": await get_record_verbose_name(g["model"], g["document"]),
            "author_name": msg.author.name if msg.author else (msg.from_email or t("System")),
            "snippet": previews[msg.id][:200],
            "message_type": msg.message_type,
            "created_date": _iso_utc(msg.created_date),
            "model": g["model"],
            "document": g["document"],
            "is_livechat": g["model"] == "HelpdeskTicket" and g["document"] in livechats,
        })
    return out


async def _conversation_feed(message_filter, unread_ids, user, payload):
    """The feed as one row per conversation, newest first: its latest message, how many
    messages it holds in this feed, and how many of those are unread for me.

    A conversation is a record's thread (model + document) or a chat channel. Grouped in one
    query; only the requested page pays for titles and previews."""
    Message = get_model("Message")
    base = message_filter & Q(message_type__neq="Tracking") & _NOT_SYSTEM_OUTBOUND
    groups = await (
        Message.filter(base).order_by()
        .annotate(last_id=Max("id"), n=Count("id"))
        .group_by("model", "document", "channel__id")
        .all()
    )
    groups = [g for g in groups if g.get("channel__id") or (g.get("model") and g.get("document"))]
    groups.sort(key=lambda g: g.get("last_id") or 0, reverse=True)
    total = len(groups)
    offset, limit = payload.offset or 0, payload.limit or 50
    page = groups[offset: offset + limit]
    if not page:
        return {"items": [], "total": total}

    def key_of(row):
        channel = row.get("channel__id") if isinstance(row, dict) else row.channel_id
        if channel:
            return ("chat", channel)
        model = row.get("model") if isinstance(row, dict) else row.model
        document = row.get("document") if isinstance(row, dict) else row.document
        return (model, document)

    last = {
        m.id: m
        for m in await Message.filter(id__in=[g["last_id"] for g in page]).prefetch_related("author").all()
    }
    unread = {}
    if unread_ids:
        for row in await Message.filter(base & Q(id__in=list(unread_ids))).values("model", "document", "channel").all():
            k = ("chat", row["channel"]) if row.get("channel") else (row["model"], row["document"])
            unread[k] = unread.get(k, 0) + 1

    chat_names = {}
    chat_ids = [g["channel__id"] for g in page if g.get("channel__id")]
    if chat_ids:
        from fullfinity.modules.core.routes.chat import _serialize_channels

        for row in await _serialize_channels(await get_model("Channel").filter(id__in=chat_ids).all(), user):
            chat_names[row["id"]] = row["name"] if row["kind"] == "Direct" else f"#{row['name']}"
    livechats = await livechat_ticket_ids(
        [g["document"] for g in page if not g.get("channel__id") and g.get("model") == "HelpdeskTicket"]
    )

    previews = await _message_previews(list(last.values()))
    items = []
    for g in page:
        msg = last.get(g["last_id"])
        if msg is None:
            continue
        k = key_of(g)
        channel_id = g.get("channel__id")
        title = (
            chat_names.get(channel_id) or t("Chat")
            if channel_id
            else await get_record_verbose_name(g["model"], g["document"])
        )
        items.append({
            "type": "conversation",
            "key": f"chat:{channel_id}" if channel_id else f"{g['model']}:{g['document']}",
            "id": msg.id,
            "title": title,
            "author": msg.author.name if msg.author else (msg.from_email or t("System")),
            "content": previews[msg.id],
            "message_type": msg.message_type,
            "date": _iso_utc(msg.created_date),
            "count": int(g.get("n") or 0),
            "unread": unread.get(k, 0),
            "read": not unread.get(k, 0),
            "model": None if channel_id else g["model"],
            "document": None if channel_id else g["document"],
            "channel_id": channel_id,
            "is_livechat": bool(not channel_id and g["model"] == "HelpdeskTicket" and g["document"] in livechats),
        })
    return {"items": items, "total": total}


class ActivityStreamController(Controller):
    _name = "activity_stream"

    @route("/api/activity-stream", methods=["POST"], auth="internal")
    async def get_activity_stream(self, request: Request, payload: StreamQueryPayload):
        """Fetch unified activity stream for current user"""
        env = env_ctx.get()
        user_id = env.user.id if env.user else env.user_id

        # Get user's contact
        user = await get_model("User").filter(id=user_id).prefetch_related("contact").first()
        contact = user.contact if user else None

        results = []

        # Fetch messages based on filter type
        if payload.filter_type in ["all", "mentions", "following"]:
            message_filter = None
            unread_ids = set()  # my unread notification inbox — the source of truth for read state

            if contact:
                # Per-recipient read lives on the FkMessageNotifiedContact junction, and the
                # badge counts the same set. Message carries no read flag of its own.
                unread_ids = set(
                    await get_model("FkMessageNotifiedContact")
                    .filter(contact=contact.id, read=False)
                    .values_list("message", flat=True)
                    .all()
                )

                if payload.unread_only:
                    # The popover inbox: exactly my unread notified messages, whatever the dimension.
                    message_filter = Q(id__in=list(unread_ids)) if unread_ids else None
                else:
                    # The three dimensions of a user's browse feed.
                    mention_q = Q(notified_contacts__in=[contact])  # @mentioned / notified
                    recipient_q = Q(contacts__in=[contact])  # a direct recipient
                    follow_q = None  # any message on a record the user follows
                    followed = await get_model("Message").followed_documents(contact.id)
                    if followed:
                        from functools import reduce
                        import operator

                        follow_q = reduce(
                            operator.or_,
                            [Q(model__eq=m) & Q(document__eq=d) for m, d in followed],
                        )

                    if payload.filter_type == "mentions":
                        message_filter = mention_q
                    elif payload.filter_type == "following":
                        message_filter = follow_q  # None → empty feed (follows nothing)
                    else:  # "all" is the UNION of the other feeds, not a separate narrower one
                        message_filter = recipient_q | mention_q
                        if follow_q is not None:
                            message_filter = message_filter | follow_q

            if message_filter is not None and not payload.unread_only:
                # The browse feed is one row per CONVERSATION — a record's thread, or a chat
                # channel — not one per message: a live chat of thirty one-line messages was
                # thirty rows. The row opens the conversation, where it can be answered.
                return await _conversation_feed(message_filter, unread_ids, user, payload)

            if message_filter is not None:
                # Field-change logs ("Record Created", "Assigned To: …") are not conversation —
                # keep them out of the chat-style feed (real messages + internal notes only).
                messages = (
                    await get_model("Message")
                    .filter(message_filter & Q(message_type__neq="Tracking"))
                    .prefetch_related("author")
                    .order_by("created_date DESC")
                    .limit(payload.limit)
                    .offset(payload.offset)
                    .all()
                )

                # A chat message (a mention in a channel) is titled by its conversation and
                # opens it; the names are read once for the page.
                chat_names = {}
                chat_ids = list({msg.channel_id for msg in messages if msg.channel_id})
                if chat_ids:
                    from fullfinity.modules.core.routes.chat import _serialize_channels

                    rows = await get_model("Channel").filter(id__in=chat_ids).all()
                    for row in await _serialize_channels(rows, user):
                        chat_names[row["id"]] = row["name"] if row["kind"] == "Direct" else f"#{row['name']}"

                previews = await _message_previews(messages)
                for msg in messages:
                    # Build title
                    author_name = msg.author.name if msg.author else t("System")
                    record_name = await get_record_verbose_name(msg.model, msg.document)

                    # Slack-style: the record is the "channel", the author is the speaker.
                    if msg.channel_id:
                        title = chat_names.get(msg.channel_id) or t("Chat")
                    else:
                        title = record_name if (msg.model and msg.document) else (msg.name or t("Message"))

                    results.append(
                        {
                            "type": "message",
                            "id": msg.id,
                            "title": title,
                            "content": previews[msg.id],
                            "author": author_name,
                            "author_avatar": None,  # feed uses initials avatars (no per-row image fetch)
                            "date": _iso_utc(msg.created_date),
                            "read": msg.id not in unread_ids,  # per-recipient, from my notified rows
                            "model": msg.model,
                            "document": msg.document,
                            "channel_id": msg.channel_id,
                            "message_type": msg.message_type,
                        }
                    )

        # Scheduled activities are reachable ONLY via the dedicated "Activities" feed —
        # never folded into "All" (which is the message/mention/following firehose). This
        # keeps the two feeds distinct instead of "All" looking like a duplicate of
        # "Activities" when there's little chat traffic.
        if payload.filter_type == "activities":
            activities = (
                await get_model("Activity")
                .filter(Q(assigned_to__id__eq=user_id) & Q(done=False))
                .prefetch_related("activity_type", "assigned_to")
                .order_by("deadline ASC")
                .limit(payload.limit)
                .offset(payload.offset)
                .all()
            )

            today = await _activities_today()

            for act in activities:
                record_name = await get_record_verbose_name(act.model, act.record)
                activity_type_name = act.activity_type.name if act.activity_type else t("Task")
                activity_icon = act.activity_type.icon if act.activity_type else None

                # Check if overdue
                is_overdue = act.deadline < today if act.deadline else False

                # The activity's own name. Its type and the record it sits on travel as their
                # own keys (`activity_type`, `record_name`) and are drawn beside it — prefixing
                # the type here showed it twice, once in the title and once as the badge.
                title = act.name or activity_type_name

                results.append(
                    {
                        "type": "activity",
                        "id": act.id,
                        "title": title,
                        "content": text_preview(act.description),
                        "activity_type": activity_type_name,
                        "activity_icon": activity_icon,
                        "date": _iso_utc(act.deadline),
                        "model": act.model,
                        "document": act.record,
                        "overdue": is_overdue,
                        # Due today or earlier — exactly what the top-bar badge counts, so the
                        # list can mark where the counted ones end and "Upcoming" begins.
                        "due": bool(act.deadline and act.deadline <= today),
                        "record_name": record_name,
                    }
                )

        # Sort combined results by date
        def sort_key(item):
            date_str = item.get("date")
            if not date_str:
                return datetime.min
            try:
                # Handle both date and datetime formats
                if "T" in date_str:
                    return datetime.fromisoformat(date_str.replace("Z", "+00:00"))
                else:
                    return datetime.fromisoformat(date_str + "T00:00:00")
            except Exception:
                return datetime.min

        # For activities, earlier deadline = higher priority, for messages newer = higher
        # So we sort differently based on type or use a unified approach
        results.sort(key=sort_key, reverse=True)

        # Apply pagination on combined results
        paginated = results[: payload.limit]

        return {"items": paginated, "total": len(results)}

    @route("/api/activity-stream/threads", methods=["POST"], auth="internal")
    async def get_message_threads(self, request: Request, payload: ThreadsQueryPayload):
        """My unread document collaboration, aggregated into one row per record (model+document)
        and paginated by recency — the document side of the unified Messages inbox. Chat
        DMs/channels are merged in on the client (they're already per-conversation).

        Scalable by construction: the heavy work is a single indexed GROUP BY over only my
        unread notified messages (counts are exact, not capped by a message window), and
        only the requested page of threads pays for a record-name + preview lookup.
        """
        env = env_ctx.get()
        user_id = env.user.id if env.user else env.user_id
        user = await get_model("User").filter(id=user_id).prefetch_related("contact").first()
        contact = user.contact if user else None
        if not contact:
            return {"items": [], "total": 0, "has_more": False}

        # My unread notifications (indexed junction). These ids drive both the grouping and
        # the per-group preview, so the list and the badge always count the same set.
        unread_ids = list(
            await get_model("FkMessageNotifiedContact")
            .filter(contact=contact.id, read=False)
            .values_list("message", flat=True)
            .all()
        )
        if not unread_ids:
            return {"items": [], "total": 0, "has_more": False}

        # One row per record. Field-change logs and channel collaboration (no model/document) are
        # not document conversations — keep them out. order_by() is cleared so the model's
        # default ordering doesn't leak into GROUP BY.
        base_q = (
            Q(id__in=unread_ids)
            & Q(message_type__neq="Tracking")
            & Q(model__neq=None)
            & Q(document__neq=None)
        )
        groups = await (
            get_model("Message")
            .filter(base_q)
            .order_by()
            .annotate(count=Count("id"), latest=Max("created_date"))
            .group_by("model", "document")
            .all()
        )

        # Distinct unread record-threads is naturally small (you don't have unread on
        # thousands of records), so sorting + slicing the group list in-app is cheap and
        # lets us paginate without a second aggregate query.
        def _grp(g, key):
            return g.get(key) if isinstance(g, dict) else getattr(g, key, None)

        groups = sorted(groups, key=lambda g: _grp(g, "latest") or datetime.min, reverse=True)
        total = len(groups)
        page = groups[payload.offset : payload.offset + payload.limit]

        # Which of my unread threads actually @mention me (vs a follow/recipient notice)?
        # A mention carries the mentioned USER's id (the editor's chip, or the older `@[id]`
        # token), so a content match on my own id is mention-specific with no false positives.
        # One bounded scan over my unread set, then a set membership check per row.
        mentioned_keys = set()
        mention_rows = await (
            get_model("Message")
            # A mention is the editor's chip carrying my user id, or the older @[id] token.
            .filter(
                Q(id__in=unread_ids)
                & (Q(content__contains=f'data-id="{user_id}"') | Q(content__contains=f"@[{user_id}]"))
            )
            .values("model", "document")
            .all()
        )
        for r in mention_rows:
            mentioned_keys.add((r.get("model") if isinstance(r, dict) else getattr(r, "model", None),
                                r.get("document") if isinstance(r, dict) else getattr(r, "document", None)))

        items = []
        # A live-chat ticket opens as a CONVERSATION in the inbox, an email ticket as a record —
        # but both are HelpdeskTicket, so the client can't tell them apart from model alone.
        # Resolved in one query for the whole page rather than per row.
        chat_ticket_ids = await livechat_ticket_ids(
            [_grp(g, "document") for g in page if _grp(g, "model") == "HelpdeskTicket"]
        )

        for g in page:
            model, document = _grp(g, "model"), _grp(g, "document")
            latest_date = _grp(g, "latest")
            # The latest unread message on this record — the preview line.
            preview = (
                await get_model("Message")
                .filter(model=model, document=document, created_date=latest_date)
                .prefetch_related("author")
                .first()
            )
            items.append(
                {
                    "model": model,
                    "document": document,
                    "title": await get_record_verbose_name(model, document),
                    "count": _grp(g, "count") or 0,
                    "author": (preview.author.name if preview and preview.author else None),
                    "snippet": (await _message_previews([preview]))[preview.id] if preview else "",
                    "date": _iso_utc(latest_date),
                    "mentioned": (model, document) in mentioned_keys,
                    # True → the client opens it as a live chat instead of navigating to the form.
                    "is_livechat": document in chat_ticket_ids if model == "HelpdeskTicket" else False,
                }
            )

        # The badge counts unread MESSAGES while `total` counts unread THREADS — different
        # numbers. Returned together so the client can refresh the badge from the same response
        # that fills the list, instead of the two drifting apart until a WS frame lands.
        unread_messages = len(unread_ids)

        return {
            "items": items,
            "total": total,
            "unread_messages": unread_messages,
            "has_more": payload.offset + payload.limit < total,
        }

    @route("/api/activity-stream/unread-count", methods=["GET"], auth="internal")
    async def get_unread_count(self, request: Request):
        """Get total unread count for notification badge"""
        env = env_ctx.get()
        user_id = env.user.id if env.user else env.user_id

        # Get user's contact_id directly — no need to hydrate User/Contact instances
        user_row = await get_model("User").filter(id=user_id).values("contact").first()
        contact_id = user_row.get("contact") if user_row else None

        message_count = 0
        if contact_id:
            # Per-recipient unread: rows in the notification junction for me that I haven't read.
            # Both columns are indexed, so this is a single cheap index count — and it's the SAME
            # set the popover lists, so badge and list always agree.
            # A mention in a chat channel is counted by that channel (its unread and mention
            # badges, which the Messages inbox adds in) — counted here too, it would be twice.
            message_count = await (
                get_model("FkMessageNotifiedContact")
                .filter(contact=contact_id, read=False, message__channel__isnull=True)
                .count()
            )

        # Count pending activities due today or earlier — the list's `due` rows.
        today = await _activities_today()
        activity_count = await (
            get_model("Activity")
            .filter(Q(assigned_to__id__eq=user_id) & Q(done=False) & Q(deadline__lte=today))
            .count()
        )

        return {
            "count": message_count + activity_count,
            "breakdown": {"messages": message_count, "activities": activity_count},
        }

    @route("/api/activity-stream/record-messages", methods=["POST"], auth="internal")
    async def get_record_messages(self, request: Request, payload: RecordMessagesPayload):
        """A record's chatter messages (newest first, paginated) for the Form Messages panel.

        The field set is defined server-side (``_CHATTER_MESSAGE_FIELDS``) so the client never
        specifies fields. A client that passed a null/omitted field list to the generic query
        endpoint fell back to full-record hydration — every relation composed onto ``Message``,
        including ones an internal user has no ACL for (e.g. campaign recipients) — which 403'd
        the whole panel. Owning the fields here keeps the contract in the backend and the query
        scoped to exactly what the panel renders.
        """
        return await record_messages_payload(
            payload.model, payload.document, page=payload.page, limit=payload.limit
        )

    @route("/api/activity-stream/model-activities", methods=["POST"], auth="internal")
    async def get_model_activities(self, request: Request, payload: ModelActivitiesPayload):
        """Every activity across all records of a model, for the List view's activity column
        (the client groups them by ``record`` into per-row indicators).

        The field set is defined server-side (``_LIST_ACTIVITY_FIELDS``) so the client never
        specifies fields — the same reason as the chatter endpoint: a null/omitted field list
        fell back to full-record hydration of every relation composed onto ``Activity``.

        An activity holds its placement as ``model`` + ``record`` — a plain integer, not a
        foreign key — so no record rule on ``Activity`` can reach the record it belongs to,
        and the rules that DO govern that record (a rep's own leads, a member's own tasks)
        cannot see this query at all. The scope therefore has to be applied here: the rows
        are re-keyed through their own model, which answers under the caller's rules, and an
        activity whose record does not come back is dropped. Without it this endpoint handed
        every internal user the titles and notes of activities sitting on records they are
        not allowed to open.
        """
        target = get_model(payload.model)  # validate (also guards the filter string below)
        from fullfinity.engine.api.api import fetch_model_data, get_registry

        filter_str = f'(Q(model__iexact="{payload.model}"))'
        data, _ = await fetch_model_data(
            "Activity",
            page=1,
            limit=None,
            filter_str=filter_str,
            model_registry=get_registry("Activity"),
            fields=list(_LIST_ACTIVITY_FIELDS),
        )

        record_ids = {row.get("record") for row in data if row.get("record")}
        if not record_ids:
            return {"data": []}
        try:
            # Archived records included on purpose: the list can be showing them, and an
            # activity that vanishes when its record is archived reads as data loss.
            visible = set(
                await target.filter(id__in=list(record_ids))
                .include_archived()
                .values_list("id", flat=True)
                .all()
            )
        except AccessError:
            # No read access to the model at all — then there is nothing on it to report.
            return {"data": []}
        return {"data": [row for row in data if row.get("record") in visible]}

    @route("/api/activity-stream/read", methods=["POST"], auth="internal")
    async def mark_read(self, request: Request, payload: MarkReadPayload):
        """Mark notification(s) read for the current user. Mirrors chat's per-user read model:
        flips `read` on MY FkMessageNotifiedContact rows. Scope is one of: a single message
        (popover tick), a whole record's messages (the Form dwell), or everything."""
        env = env_ctx.get()
        user_id = env.user.id if env.user else env.user_id
        user_row = await get_model("User").filter(id=user_id).values("contact").first()
        contact_id = user_row.get("contact") if user_row else None
        if not contact_id:
            return {"updated": 0}

        Notified = get_model("FkMessageNotifiedContact")
        q = Q(contact=contact_id) & Q(read=False)
        if payload.message_id:
            q = q & Q(message=payload.message_id)
        elif payload.model and payload.document:
            # All messages on this record (the natural "I've seen it" when you open the Form).
            msg_ids = await (
                get_model("Message")
                .filter(model=payload.model, document=payload.document)
                .values_list("id", flat=True)
                .all()
            )
            if not msg_ids:
                return {"updated": 0}
            q = q & Q(message__in=list(msg_ids))
        elif not payload.all:
            # No scope given and not an explicit "mark all" — do nothing rather than wipe.
            return {"updated": 0}

        rows = await Notified.filter(q).all()
        if rows:
            await Notified.update(rows, read=True)
        return {"updated": len(rows)}
