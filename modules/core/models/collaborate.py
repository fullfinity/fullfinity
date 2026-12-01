# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.numbering import after_numbering, is_pending
from fullfinity.engine.middleware import get_field_info
from fullfinity.engine.fields import humanize_name
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.api.api import record_currency_display
from fullfinity.engine.utils import text_preview
from datetime import date, datetime, time
from decimal import Decimal
import json
import uuid
import re


async def staff_user_ids(limit_to=None):
    """Ids of the accounts a workspace-wide channel is for: active staff logins.

    Staff is asked positively — every account answers the mandatory "User Type" category, so
    holding Internal IS the question, and a portal or public login (a customer, a visitor)
    simply answers it differently. A service account is excluded on top of that: it is an
    integration's credential, cannot hold a session, and would sit in every channel as a
    member that never reads a word. The built-in template accounts (System, Guest, Portal,
    Default) are archived and drop out with them.

    Same predicate the relation pickers apply in `User.name_search` — one question, one
    answer, wherever the app asks who the colleagues are.
    """
    User = get_model("User")
    q = (
        Q(active=True)
        & Q(service_account=False)
        & Q(groups__identifier="core_internal")
    )
    if limit_to is not None:
        q = q & Q(id__in=list(limit_to))
    return await User.filter(q).values_list("id", flat=True).all()


async def parse_mentions(body: str):
    """The staff a message body mentions, as their Contacts, in order and without repeats.

    A mention is stored as the chip the editor draws — ``<span data-mention data-id="12">@Ana
    Ruiz</span>`` — read by the USER id it carries (see `mentioned_user_ids`, which also reads
    the older ``@[12]`` token). Typed forms are accepted too: ``@"Full Name"`` and ``@name``.
    The chips are taken out of the text before the typed forms are looked for, so the name a
    chip SHOWS ("@Ana Ruiz") can never also mention someone else called "Ana".
    """
    if not body:
        return []

    User = get_model("User")
    mentioned_contacts = []

    def add(contact):
        if contact and contact not in mentioned_contacts:
            mentioned_contacts.append(contact)

    ids = mentioned_user_ids(body)
    if ids:
        users = {u.id: u for u in await User.filter(id__in=ids).prefetch_related("contact").all()}
        for uid in ids:
            if uid in users:
                add(users[uid].contact)

    text = _MENTION_CHIP_RE.sub("", body)
    text = re.sub(r"@\[\d+\]", "", text)

    for match in re.finditer(r'@"([^"]+)"', text):
        user = await User.filter(contact__name__iexact=match.group(1)).prefetch_related("contact").first()
        add(user.contact if user else None)

    for match in re.finditer(r'@(\w+)(?!\[|")', text):
        # User has no separate login/username field: a one-word name.
        user = await User.filter(name__iexact=match.group(1)).prefetch_related("contact").first()
        add(user.contact if user else None)

    return mentioned_contacts


# A whole mention chip, for taking it out of the text (see parse_mentions).
_MENTION_CHIP_RE = re.compile(r"<span[^>]*\bdata-mention\b[^>]*>.*?</span>", re.S)


async def mention_chip(user_id: int) -> str:
    """The stored form of a mention of this user: the chip the editors draw."""
    from html import escape

    with elevate():
        name = await get_model("User").filter(id=user_id).values_list("name", flat=True).first()
    return f'<span data-mention="" data-id="{int(user_id)}">@{escape(name or str(user_id))}</span>'


def _format_tracked_value(value, change):
    """One side of a change, as text — for the stored fallback line only.

    Money goes through the same `format_monetary` the reports and the portal use, with the
    currency's symbol, placement and decimals. The line is stored in the SOURCE language, so
    its punctuation is the source language's too (`locale=None`, as the plain numbers below
    are): it is written once and read by everyone. The reader's OWN formatting is applied to
    `tracking_changes` at render time, where it belongs.
    """
    if value is None or value == "":
        return "—"
    if change["type"] == "Monetary" and isinstance(value, (int, float)):
        return format_monetary(value, change.get("currency"), locale=None)
    if change["type"] in _NUMERIC_FIELD_TYPES and isinstance(value, (int, float)):
        return f"{value:,.0f}" if change["type"] in ("Integer", "BigInt") else f"{value:,.2f}"
    return str(value)


def format_diff_as_html(changes, model=None):
    """The change list as a plain HTML line per change — `Message.content`.

    This is the FALLBACK, not the record of what happened: it is written in the source
    language with the writer's field captions baked in, and nothing can re-render it for a
    reader in another language. `Message.tracking_changes` carries the same information
    structured, and every surface that can should render that instead. Content stays
    because it is what a plain reader of the table sees, and what rows written before the
    structured payload existed still hold.
    """
    return "".join(
        f"{change['label']}: {_format_tracked_value(change['old'], change)} → "
        f"{_format_tracked_value(change['new'], change)}<br/>"
        for change in changes
    )


async def _get_record_verbose_name(record):
    """Get display name from a record instance."""
    await record.get_display_name()
    return record.display_name or str(record.id)


def _is_lazy_relation(value):
    """Check if a value is a LazyRelation (unfetched relation)."""
    # LazyRelation has _instance and _field_name in __slots__
    return hasattr(value, "_instance") and hasattr(value, "_field_name")


def _get_record_id(value):
    """Extract the ID from a value that could be an int or a model instance."""
    if value is None:
        return None
    if isinstance(value, int):
        return value

    # Check if it's a LazyRelation (unfetched relation)
    if _is_lazy_relation(value):
        # It's a LazyRelation - get the FK id from the parent instance
        # Use object.__getattribute__ to bypass LazyRelation's __getattribute__ which raises errors
        instance = object.__getattribute__(value, "_instance")
        field_name = object.__getattribute__(value, "_field_name")
        # The FK id is stored as <field_name>_id, and a LazyRelation only ever stands
        # for a relation — so that accessor always exists here. The `_data` fallback
        # this used to carry was unreachable.
        return getattr(instance, f"{field_name}_id", None)

    # Regular model instance - get id attribute
    if hasattr(value, "id"):
        return value.id
    return None


# Numeric field types whose ZERO is "nothing yet" rather than a figure someone chose. A
# money or quantity column that has never been written reads as None and lands on 0.0 the
# first time it is, and calling that a change put "Amount Due: None → 0.0" in the log of
# every new record. Only BOTH sides being empty skips the entry, so 5 → 0 — a real edit to
# a real number — is still logged.
_NUMERIC_FIELD_TYPES = frozenset({"Integer", "BigInt", "Float", "Monetary"})

# Field types whose value is a readable English string we ship (a Selection's choices are
# the labels themselves), so the reader's client can translate it the same way it
# translates the caption. Anything else is the customer's own data and is never looked up.
_TRANSLATABLE_VALUE_TYPES = frozenset({"Selection"})


def _json_safe(value):
    """A tracked value in a form the structured payload can actually hold.

    `tracking_changes` is a JSON column, and the write path hands us whatever the field's
    Python type is — a `date`, a `datetime`, a `Decimal`. Those are not JSON, and the field
    rejects the whole entry rather than storing part of it, so a single unconverted date
    would have taken out the log line it belongs to. The entry keeps the field's declared
    `type` beside the value, so a date narrowed to its ISO text here is still read back as
    a date by whoever renders it.
    """
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return str(value)


def _is_empty_value(value, numeric=False):
    """Whether a value counts as "nothing" for tracking purposes."""
    if value is None:
        return True
    if isinstance(value, str) and value == "":
        return True
    # Before the numeric test: a bool IS an int in Python, and False is already empty.
    if isinstance(value, bool):
        return value is False
    if numeric and isinstance(value, (int, float)) and value == 0:
        return True
    return False


async def calculate_diff(old_vals, new_vals, model, document=None):
    """The tracked changes in `new_vals`, as an ordered list of change entries.

    Each entry is ``{"field", "label", "type", "old", "new"}`` — plus ``"currency"`` for a
    Monetary — where `label` is the field's caption in the SOURCE language and the values
    are raw: a number stays a number, a relation becomes its display name. Nothing is
    formatted and nothing is translated here, because a line turned into a string at write
    time is stuck in the writer's language and the writer's punctuation for good; the
    reader's client formats `Message.tracking_changes` instead.

    **What earns an entry is `Field.is_tracked`** (see `engine/fields.py`): an explicit
    `track=`, else the per-type default, and never a value the ORM derives on its own. A
    rollup moving is a consequence of the change that moved it, and that change is already
    logged — an invoice reaching Paid is worth a line, its `amount_due` hitting zero is the
    same event spelled worse. A derived value that genuinely IS the event says `track=True`
    and comes back. `store=False` is excluded on the same principle: a mirrored value's
    real edit belongs to the record it is mirrored from.

    `document` is the record's id, needed only to resolve the currency a money change is
    denominated in — one query, and only when money actually moved.
    """
    changes = []
    model_class = get_model(model)
    currency_cache = {}

    for key, new_value in new_vals.items():
        field_def = model_class._fields.get(key) if model_class else None

        # Unknown fields (not in the model's field definitions) and anything the field
        # itself says is not tracked — system stamps, blobs, and every derived value.
        if not field_def or not field_def.is_tracked:
            continue

        # store=False — a related mirror or a transient compute. Tracked on its source.
        if not field_def.store:
            continue

        field_type, rel_model, _, _ = get_field_info(key, model)

        # O2M/M2M arrive as command arrays describing a bulk splice, which is not a
        # before/after a reader can act on.
        if field_type in ("OneToMany", "ManyToMany"):
            continue

        old_value = old_vals.get(key)
        # A document number not issued yet (engine/numbering.py) is, to a reader, no number:
        # the placeholder step logs nothing, and the real number logs "— → INV-0001" when it
        # is taken at the end of the transaction.
        if is_pending(old_value):
            old_value = None
        if is_pending(new_value):
            new_value = None

        numeric = field_type in _NUMERIC_FIELD_TYPES
        if _is_empty_value(old_value, numeric) and _is_empty_value(new_value, numeric):
            continue

        if field_type in ("ManyToOne", "OneToOne"):
            # Compare by id — two hydrations of the same row are different objects.
            if _get_record_id(old_value) == _get_record_id(new_value):
                continue
            old_value = await _relation_display(old_value, rel_model)
            new_value = await _relation_display(new_value, rel_model)
            if old_value == new_value:
                continue
        elif old_value == new_value:
            continue

        change = {
            "field": key,
            # The caption in the SOURCE language, never `t()`-ed: the English text IS the
            # catalogue key, so storing it untranslated is what lets the reader's client
            # look it up in THEIR language years later. `field_label()` would resolve it
            # in the writer's language and freeze it there.
            "label": field_def.description or humanize_name(key),
            "type": field_type,
            "old": _json_safe(old_value),
            "new": _json_safe(new_value),
            "translate_value": field_type in _TRANSLATABLE_VALUE_TYPES,
        }
        if field_type == "Monetary" and document:
            change["currency"] = await _money_currency(
                model, document, field_def.currency_field, currency_cache
            )
        changes.append(change)

    return changes


async def _relation_display(value, rel_model):
    """A related record's display name, from whatever the write path handed us — an id, a
    hydrated record, or an unfetched relation.

    Read elevated: it is the name the record's own form already shows for this link, and
    the writer need not hold the linked model's app. Read as them, linking an appointment to
    the meeting it created — the meeting's app being one a receptionist does not have —
    refused the whole save while writing its history line."""
    if not value:
        return None
    if isinstance(value, int):
        with elevate():
            record = await get_model(rel_model).filter(id=value).first()
            return (await _get_record_verbose_name(record)) if record else None
    if _is_lazy_relation(value):
        record_id = _get_record_id(value)
        if not record_id:
            return None
        with elevate():
            record = await get_model(rel_model).filter(id=record_id).first()
            return (await _get_record_verbose_name(record)) if record else None
    if hasattr(value, "id"):
        return await _get_record_verbose_name(value)
    return None


async def _money_currency(model, document, currency_field, cache):
    """The currency a money change is denominated in, as its printing properties.

    Cached per currency field for the life of one diff, so a record whose six amounts all
    moved together resolves its currency once rather than six times.
    """
    if not currency_field:
        return None
    if currency_field not in cache:
        cache[currency_field] = await record_currency_display(model, document, currency_field)
    return cache[currency_field]


# What a change-log entry (`message_type="Tracking"`) says, and about what: frozen once
# written (`Message.update`).
# What a message says and where it sits — the author's to change (see `Message.update`).
_AUTHORED_FIELDS = frozenset({
    "content", "name", "author", "from_email", "message_type", "model", "document", "channel", "parent",
})

_TRACKING_CONTENT_FIELDS = frozenset({
    "content", "tracking_changes", "model", "document", "author", "from_email", "message_type",
    "name", "created_date", "created_by",
})


class Message(Model):
    _verbose_name = "Message"
    _order_by = ["created_date DESC"]
    # Almost every collaboration/feed/live-chat read filters a record's thread by (model, document) —
    # without this it's a sequential scan of the (large) Message table per query.
    _composite_indexes = [
        ("model", "document"),
    ]

    content = Text(description="Message Content", searchable=True)
    name = Text(description="Subject")
    from_email = Char(max_length=255, description="From")
    author = ManyToOne(
        "Contact",
        related_name="messages",
        description="Author",
        on_delete="SET NULL",
    )
    message_type = Selection(
        choices=["Message", "Note", "Tracking"],
        default="Message",
        max_length=50,
        description="Message Type",
    )
    channel = ManyToOne(
        "Channel",
        related_name="messages",
        on_delete="CASCADE",
        description="Related Channel",
    )
    document = Integer(
        nullable=True,
        description="Document ID",
    )
    model = Char(
        max_length=255,
        description="Model",
    )
    parent = ManyToOne(
        "Message",
        related_name="child_messages",
        on_delete="CASCADE",
        description="Parent",
    )
    # A pin is the record's, not one reader's: the standing instruction on an account
    # ("bill this one quarterly", "never ship without a PO") is worth exactly as much to
    # the colleague opening the record tomorrow. Only a Note carries one — see set_pinned.
    pinned = Boolean(
        default=False,
        description="Pinned",
        hint="Keep this note at the top of the record's messages.",
    )
    contacts = ManyToMany(
        "Contact",
        related_name="related_messages",
        through="FkMessageContact",
        description="Receipents",
    )
    notified_contacts = ManyToMany(
        "Contact",
        related_name="related_notified_messages",
        through="FkMessageNotifiedContact",
        description="Notified Contacts",
        clone=False,
    )
    attachments = ManyToMany(
        "Attachment",
        related_name="related_messages",
        through="FkMessageAttachment",
        description="Attachments",
    )

    tracking_identifier = Text(
        description="Tracking Identifer",
        index=True,
    )
    # A change-log entry's content, STRUCTURED — `{"event": "created"}`, or
    # `{"event": "changed", "changes": [{field, label, type, old, new, currency?}, ...]}`.
    #
    # It exists because `content` cannot be re-read: a line composed at write time carries
    # the writer's language and the writer's number punctuation, so a colleague reading the
    # same record in Arabic a year later gets English captions and Latin separators, and a
    # money change gets whatever `str(2082239.5)` prints. Holding the values raw lets the
    # reader's client resolve the caption through the ordinary catalogue (the English text
    # IS the key) and format the amount in the currency's own convention.
    #
    # Only a `Tracking` message has one; `content` stays the readable fallback.
    tracking_changes = JSON(
        description="Tracking Changes",
        hint="The structured content of a change-log entry.",
    )

    user_actions = ManyToMany(
        "User",
        related_name="message_actions",
        through="FkMessageUser",
        description="User Actions",
        clone=False,
    )
    # A chat message its author corrected or withdrew. `edited_at` is when the text last
    # changed (shown as "edited"); `deleted_at` marks a thread's first message whose author
    # deleted it while replies still hang off it — the replies are other people's words, so
    # the message stays as a "deleted" placeholder instead of taking them with it.
    edited_at = Datetime(description="Edited At", clone=False)
    deleted_at = Datetime(description="Deleted At", clone=False)

    async def create(cls, records):
        """Every message live-appends to whoever has its record open.

        On the WRITE, not in the callers: messages are created by `create_message`, by the
        portal reply route, by live chat, by field-change tracking and by any module that
        logs a note — and each one that forgot would leave an open screen showing a thread
        that is missing the message. Nobody should have to remember this, so nobody is
        asked to.

        Silent, and distinct from being *notified*: a viewer sees the thread stay honest;
        being told about it (bell, toast, inbox, email) is `send`/`notify_record_followers`
        and aimed at people who are elsewhere."""
        result = await super().create(records)
        try:
            from fullfinity.engine.websocket import notify_record_message

            for message in result:
                if message.model and message.document:
                    await notify_record_message(message.model, message.document, message.id)
        except Exception:
            # A live update is a courtesy; failing one must not fail the message.
            pass
        return result

    async def update(cls, records, **vals):
        """What a message SAYS is its author's; a change-log entry is kept exactly as written.

        Colleagues share a thread, not a pen: the record rule lets anyone who can read a
        message pin it, mark it delivered, link who it reached — workflow other people's code
        legitimately writes on rows it did not author. The words, the subject, who wrote it
        and where it sits are a different matter, and only the author changes those. Engine
        and system work (an inbound mail being filed, a send being retried) runs elevated.

        A change-log entry is kept exactly as it was written.

        The `Tracking` rows ARE the record's audit trail — who changed which field from what
        to what, and when. A trail its readers can rewrite proves nothing, and bookkeeping
        law requires the log of changes to be as unalterable as the bookings themselves. So
        what an entry says, about which record, by whom, cannot change; reader-side state
        (read marks and the like) still can."""
        if vals.keys() & _TRACKING_CONTENT_FIELDS:
            for record in records:
                if record.message_type == "Tracking":
                    raise UserError(t("A change-log entry records what happened and cannot be edited."))
        if vals.keys() & _AUTHORED_FIELDS and not elevate_ctx.get():
            env = env_ctx.get()
            my_contact = None
            if env is not None and env.user_id:
                my_contact = await get_model("User").filter(id=env.user_id).values_list("contact", flat=True).first()
            for record in records:
                if record.author_id != my_contact:
                    raise AccessError(t("Only the author can change what a message says."))
        return await super().update(records, **vals)

    async def delete(cls, records):
        """A change-log entry cannot be deleted either — see `update` — by anyone, an
        administrator included.

        It goes only WITH its record: deleting a record clears the entries about it, and
        that sweep (`Model.delete`) runs elevated, as the engine's own cleanup. A record
        whose history must be kept cannot be deleted in the first place (a posted booking,
        or anything it names). Uninstalling a module clears its models' entries along with
        their tables."""
        if elevate_ctx.get():
            return await super().delete(records)
        for record in records:
            if record.message_type == "Tracking":
                raise UserError(t("A change-log entry records what happened and cannot be deleted."))
        return await super().delete(records)

    async def set_pinned(self, pinned: bool = True):
        """Pin (or unpin) an internal note so it leads the record's message panel.

        **Only a Note may be pinned.** A Message is correspondence — it went out to the
        customer and its place in the thread is when it was sent; a Tracking row is an
        audit entry nobody authored. Neither is something a colleague *decides* is worth
        keeping in front of the next person to open the record, which is the whole point
        of a pin. The screen only offers the control on a note; this is the same rule at
        the write, so no other caller can smuggle a pinned email to the top.

        The pin is shared, not per-reader: it is a property of the record's thread, like
        the note itself. Every open copy of the panel is told so it reorders in place —
        the same live channel a new message rides.
        """
        if self.message_type != "Note":
            raise UserError(t("Only internal notes can be pinned."))
        pinned = bool(pinned)
        if self.pinned != pinned:
            await self.update(pinned=pinned)
            try:
                from fullfinity.engine.websocket import notify_record_message

                if self.model and self.document:
                    await notify_record_message(self.model, self.document, self.id)
            except Exception:
                # A live update is a courtesy; failing one must not fail the pin.
                pass
        return pinned

    async def log_field_change(cls, model, document, vals, old_vals, create=False, _numbered=False, company=None):
        """Write one change-log entry for a record — the chatter's "Change" line.

        The entry carries its content twice on purpose: `tracking_changes` is the
        structured record (field, source-language caption, raw values, currency) that a
        reader's client renders in THEIR language and punctuation, and `content` is the
        source-language line that a plain reader of the table — the portal, an export, a
        row written before the structured payload existed — still has to be able to read.

        `company` (a Company record) says the change applies to that company only — a
        record shared across companies whose value differs per company, such as an
        account's per-company number. The entry then names the company first, so a reader
        of the shared record's history can tell whose number changed.
        """
        new_vals = dict(vals)

        env = env_ctx.get()
        current_user = env.user
        author_id = current_user.id if current_user else env.user_id

        # Skip tracking for Message model
        if model == "Message":
            return

        # Skip if no meaningful changes (only last_update_date or empty)
        if not create and (not new_vals or (len(new_vals) == 1 and "last_update_date" in new_vals)):
            return

        model_class = get_model(model)

        # Skip tracking for transient models (wizards) - they don't persist
        if getattr(model_class, "_transient", False):
            return

        if create:
            # A creation is an EVENT, not a change: there is no before, and the fields the
            # record was born with are on the record for anyone to read. Its own payload
            # keeps the panel from badging it as a change and lets the client name it in
            # the reader's language — the literal below is only the plain-text fallback.
            changes = []
            tracking = {"event": "created"}
            content = "Record Created"
        else:
            changes = await calculate_diff(
                old_vals=old_vals, new_vals=new_vals, model=model, document=document
            )
            if not changes:
                return
            if not _numbered and any(is_pending(c["old"]) or is_pending(c["new"]) for c in changes):
                # A linked record shown by a number not issued yet (a payment's journal entry,
                # just posted). Written once the numbers exist, from the same before/after, so
                # the line names the real number — see engine/numbering.py.
                async def _write_when_numbered():
                    await cls.log_field_change(model, document, new_vals, old_vals, _numbered=True, company=company)

                await after_numbering(_write_when_numbered)
                return
            if company is not None:
                # Shown as the company the change is for: a value with nothing before it
                # reads as just "Company: <name>".
                changes.insert(0, {
                    "field": "company",
                    "label": "Company",
                    "type": "ManyToOne",
                    "old": None,
                    "new": await _get_record_verbose_name(company),
                    "translate_value": False,
                })
            tracking = {"event": "changed", "changes": changes}
            content = format_diff_as_html(changes)

        author = None
        user = None
        if author_id:
            user_class = get_model("User")
            user = await user_class.filter(id=author_id).prefetch_related("contact").first()
            if user:
                author = user.contact

        from_email = None

        if user and user.name and user.name.strip() != "":
            from_email = user.name
            if user.email:
                from_email = f"{from_email} <{user.email}>"

        if content != "":
            await get_model("Message").create(
                model=model,
                document=int(document),
                author=author,
                from_email=from_email or "Bot",
                message_type="Tracking",
                content=content,
                tracking_changes=tracking,
            )

    async def create_message(
        cls,
        body: str,
        subject: str,
        author,
        message_type: str,
        model: str,
        document: int,
        contacts: list,
        attachments: list,
        send=False,
        send_immediately=False,
        layout="Personal",
        notify=(),
    ):
        # `layout` (see EMAIL_LAYOUTS) dresses the email this sends, if any. A message posted to
        # a record's thread is a person writing, so it goes out "Personal" — plain, signed by
        # them. A caller posting a rendered document template, or a system notice that emails
        # its recipients, says "Branded".
        # Create the message instance
        # No `from_email`: the `author` FK records who wrote it, and on an outbound message the
        # field means an explicit sender override (see EmailMessage.queue_email). Setting it to
        # the author's own address here suppressed the sending identity at delivery.
        message_instance = await cls.create(
            content=body,
            name=subject,
            author=author,
            message_type=message_type,
            model=model,
            document=document,
        )

        # Collect contacts to add (using command array format for ManyToMany)
        contact_emails = []
        contact_instances = []
        contact_ids_to_link = []

        for contact in contacts:
            contact_id = contact[-1]  # Assuming the ID is the last element in the list
            contact_instance = await get_model("Contact").filter(id=contact_id).get()
            contact_ids_to_link.append(contact_id)

            if contact_instance.email:
                contact_emails.append(contact_instance.email)
            contact_instances.append(contact_instance)

        # Parse @mentions from message body and add them as contacts. `notify` names people to
        # address exactly as if the body had mentioned them — who a reply answers (see `reply`).
        # The mention rules then decide what reaching them means: on a message they are
        # recipients; on a note only STAFF are reached, so a note can never leak to a customer.
        mentioned_contacts = await parse_mentions(body)
        for contact in notify or ():
            if contact is not None and contact not in mentioned_contacts:
                mentioned_contacts.append(contact)
        for mentioned_contact in mentioned_contacts:
            if mentioned_contact not in contact_instances:
                contact_ids_to_link.append(mentioned_contact.id)
                contact_instances.append(mentioned_contact)
                if mentioned_contact.email:
                    contact_emails.append(mentioned_contact.email)

        # Process attachments and collect IDs
        message_attachments = []
        attachment_commands = []

        for attachment in attachments:
            command_type = attachment[0]  # "create", "unlink", or "link"
            attachment_id_or_data = attachment[1]
            attachment_data = attachment[2] if len(attachment) > 2 else None

            if command_type == "create" and attachment_data:
                attachment_instance = await get_model("Attachment").create(
                    name=attachment_data["name"],
                    base64=attachment_data["base64"],
                    model=model,
                    record=document,
                )
                attachment_commands.append(["link", attachment_instance.id])
                message_attachments.append(attachment_instance)
            elif command_type == "unlink":
                attachment_id = attachment_id_or_data  # ID to unlink
                if attachment_id:
                    attachment_commands.append(["unlink", attachment_id])
            elif command_type == "link":
                attachment_id = attachment_id_or_data  # ID to link
                if attachment_id:
                    # `get()` is a QuerySet method, not a Model one — this branch raised
                    # AttributeError for every caller linking an existing attachment.
                    attachment_instance = await get_model("Attachment").filter(id=attachment_id).get()
                    attachment_commands.append(["link", attachment_id])
                    message_attachments.append(attachment_instance)

        # Generate tracking identifier if not already present
        if not message_instance.tracking_identifier and env_ctx.get():
            message_instance.tracking_identifier = env_ctx.get().db_name + "_" + str(uuid.uuid4()) + "@fullfinity"

        notified_contact_ids = []
        if send:
            # The record's followers — the standing half of the audience (mentions are added
            # via contact_instances by the caller that parsed the body).
            follower_contact_instances = await cls.record_followers(model, document)

            # Add unique follower contacts to the contact_ids_to_link
            for contact in follower_contact_instances:
                if contact not in contact_instances:
                    contact_ids_to_link.append(contact.id)

            # Get notified_contacts excluding the author (respects notification preferences)
            notified_contact_ids = await cls.set_notified_contacts(
                message_instance, follower_contact_instances + contact_instances, author, model, document
            )

            # Email goes to everyone whose preference for THIS record is Email — their override
            # if they set one, else their own default. The record's external party
            # (customer/vendor) is reached here because it is a follower — declared via
            # _follow_fields — and, having no login, has no preference: always emailed.
            all_contacts = [c for c in set(follower_contact_instances + contact_instances) if c != author]
            preferences = await get_model("NotificationPreference").for_contacts(all_contacts, model, document)
            email_recipients = list({
                c.email for c in all_contacts
                if c.email and preferences[c.id][1] == "Email"
            })

            # Refuse only when the message reaches NOBODY. Followers who chose "In App" are
            # reached by the inbox, not by email — a record whose whole audience prefers that
            # must still accept a message.
            if not email_recipients and not notified_contact_ids:
                raise UserError(t("No one would receive this message. Add followers, or recipients with an email address."))

        # Complete the row BEFORE handing it to the send. `send_immediately=True` — what the
        # composer uses — delivers inline, and delivery reads the message's own recipients to
        # localize the chrome it adds. Linking them afterwards meant the row was still
        # anonymous at the moment it was transmitted.
        # A message that is not sent (a Log Note) still owes the people it @mentions a
        # notification — naming a colleague is asking for their attention. Only the people
        # MENTIONED, never the record's followers, and only staff: a note is internal, so it
        # must not reach a customer or vendor even when someone mentions their portal login.
        mention_email_recipients = []
        if not send and mentioned_contacts and model and document:
            internal_mentions = await cls._internal_contacts(mentioned_contacts)
            if internal_mentions:
                notified_contact_ids = await cls.set_notified_contacts(
                    message_instance, internal_mentions, author, model, document
                )
                preferences = await get_model("NotificationPreference").for_contacts(
                    internal_mentions, model, document
                )
                mention_email_recipients = list({
                    c.email for c in internal_mentions
                    if c != author and c.email and preferences[c.id][1] == "Email"
                })

        update_data = {}
        if contact_ids_to_link:
            update_data["contacts"] = [["link", cid] for cid in contact_ids_to_link]
        if notified_contact_ids:
            update_data["notified_contacts"] = [["link", cid] for cid in notified_contact_ids]
        if attachment_commands:
            update_data["attachments"] = attachment_commands

        if update_data:
            await message_instance.update(**update_data)
        else:
            await message_instance.save()

        if send and email_recipients:
            # Send email to recipients who have email preference
            await get_model("OutgoingMailServer").send_email(
                contact_emails=email_recipients,
                author=author,
                subject=subject,
                body=body,
                attachments=message_attachments,
                tracking_identifier=message_instance.tracking_identifier,
                layout=layout,
                message=message_instance,
                send_immediately=send_immediately,
            )

        if mention_email_recipients:
            # A standalone email, deliberately NOT this row: handing the note to the send
            # would turn it into an outbound email on the record's thread. Unanchored too, so
            # nothing about it lands where a portal reader of the record could see it.
            await get_model("OutgoingMailServer").send_email(
                contact_emails=mention_email_recipients,
                author=author,
                subject=subject or t("You were mentioned in a note"),
                body=body,
                attachments=message_attachments,
                tracking_identifier=None,
                layout=layout,
            )

        return message_instance

    async def reply(self, body: str, author, attachments=()):
        """Answer this message on its record — in KIND.

        A reply to an internal note is a note: the team discussion stays the team's, even when
        the reply is written somewhere that does not show the note beside it (the Collaborate
        feed). A reply to a message is a message to the record's people. Either way the author
        of what is being answered is addressed, so they learn of the answer — a note otherwise
        notifies nobody. Decided here, from the message itself, so no screen has to get it
        right on its own."""
        if self.message_type not in ("Message", "Note") or not self.model or not self.document:
            raise UserError(t("Only a message or a note on a record can be replied to."))
        await self.fetch_related("author")
        is_note = self.message_type == "Note"
        return await type(self).create_message(
            body=body,
            subject="",
            author=author,
            message_type=self.message_type,
            model=self.model,
            document=self.document,
            contacts=[],
            attachments=list(attachments or ()),
            send=not is_note,
            send_immediately=False,  # queued for delivery, as the record composer queues
            notify=[self.author] if self.author and (author is None or self.author.id != author.id) else [],
        )

    async def _internal_contacts(cls, contacts):
        """The subset of `contacts` whose login is an active staff account — who an internal
        note may reach."""
        contact_ids = [c.id for c in contacts]
        if not contact_ids:
            return []
        users = await (
            get_model("User").filter(contact__in=contact_ids).with_fields("id", "contact").all()
        )
        staff = set(await staff_user_ids(limit_to=[u.id for u in users]))
        staff_contacts = {u.contact_id for u in users if u.id in staff}
        return [c for c in contacts if c.id in staff_contacts]

    async def notification_payload(self):
        """The one 'you received a message' notification shape — who said what, on which
        record. Every notifier (follower/mention, helpdesk reply, live chat, …) builds it
        here so the in-app toast, the bell, and Web Push are all consistent and meaningful.
        Carries model/document/message_id for click-through; title/body for display."""
        await self.fetch_related("author")
        who = (self.author.name if self.author else None) or self.from_email or "Someone"
        body = self.name or text_preview(self.content) or "New message"
        return {
            "kind": "message",
            "model": self.model,
            "document": self.document,
            "message_id": self.id,
            "title": who,
            "body": body[:140],
        }

    async def record_followers(cls, model, document):
        """The followers of a record — the standing half of a message's audience (the other
        half being the message's own @mentions). One place builds it so every caller asks the
        same question the same way. Reads the record's navigable `followers` M2M(Contact);
        a model with no such relation (not _collaborate) simply has no standing audience."""
        model_class = get_model(model)
        if "followers" not in model_class._fields:
            return []
        # `skip_calculated_fields` because the answer is one junction table away and
        # nothing else on the host record is read. Without it, asking who follows a sale
        # order ran EVERY non-stored compute the order declares — the smart-button counts,
        # the tax rollup, and a delivery-chain walk that is a query per hop — 22 queries to
        # return a list of contacts, on every form that carries a chatter.
        rec = (
            await model_class.filter(id=document)
            .skip_calculated_fields()
            .prefetch_related("followers")
            .first()
        )
        if not rec:
            return []
        return list(rec.followers or [])

    async def followed_documents(cls, contact_id):
        """Every (model, document) this contact follows, gathered across every model's
        `followers` junction in a single UNION query — the cross-model replacement for
        the old generic Followers table (used by the activity feed's 'following' dimension).
        Returns a list of (model_name, document_id) tuples."""
        env = env_ctx.get()
        parts = []
        seen_tables = set()
        for model_cls in env.model_cache.values():
            field = model_cls._fields.get("followers")
            if not isinstance(field, ManyToMany) or not field.through:
                continue
            through_cls = env.model_cache.get(field.through)
            if not through_cls or through_cls._table_name in seen_tables:
                continue
            seen_tables.add(through_cls._table_name)
            host_fk, contact_fk = through_cls._through_fields
            clean_name = model_cls.__name__.replace("fullfinity.", "")
            # model name / column / table all come from the trusted registry (never user
            # input); contact_id is parameterized.
            parts.append(
                f"SELECT '{clean_name}' AS model, \"{host_fk}_id\" AS document "
                f"FROM \"{through_cls._table_name}\" WHERE \"{contact_fk}_id\" = $1"
            )
        if not parts:
            return []
        rows = await env.conn.fetch(" UNION ALL ".join(parts), contact_id)
        return [(r["model"], r["document"]) for r in rows]

    async def set_notified_contacts(cls, message_instance, contact_instances, author, model=None, document=None):
        """
        Collect notified_contacts to add, respecting notification preferences.
        Returns a list of contact IDs that should be added to notified_contacts.
        Also sends WebSocket notifications to users who should receive in-app notifications.

        :param message_instance: The instance of the message (used for WebSocket notifications).
        :param contact_instances: A list of contact instances (followers + explicit contacts).
        :param author: The author (Contact object) to exclude from the notified contacts.
        :param model: The model name for checking preferences.
        :param document: The document ID for checking preferences.
        :return: List of contact IDs to add to notified_contacts.
        """
        from fullfinity.engine.websocket import send_activity_update
        from fullfinity.engine.push import send_push

        notified_contact_ids = []
        user_ids = []

        audience = []
        for contact in contact_instances:
            if contact != author and contact not in audience:
                audience.append(contact)
        preferences = await get_model("NotificationPreference").for_contacts(audience, model, document)

        for contact in audience:
            user_id, preference = preferences[contact.id]
            # "Never" on this record: no inbox row, no toast, no push.
            if preference == "Never":
                continue
            # Live toast/push only for a message ON a record (unchanged from before).
            if user_id and model:
                user_ids.append(user_id)
            notified_contact_ids.append(contact.id)

        # One notification shape (Message.notification_payload) for every surface — the in-app
        # WS push (toast + bell + feed) and OS-level Web Push — so it's consistent everywhere.
        payload = await message_instance.notification_payload()
        # Deep link: the Shell reads open_model/open_document and opens the record's Form.
        push_url = f"/app?open_model={model}&open_document={document}" if model and document else "/app"

        # Deferred to AFTER COMMIT, deliberately. The frame tells the client "something changed,
        # go re-read your unread count" — and the client obliges immediately. Sent inline, that
        # re-read opens its own transaction and cannot see these still-uncommitted notification
        # rows, so the badge came back with the OLD number and only caught up when the user next
        # opened the popover. The toast still appeared (it carries its text in the payload), which
        # made the badge look broken while delivery was working fine.

        async def _deliver():
            for user_id in user_ids:
                await send_activity_update(user_id, payload)
                await send_push(user_id, title=payload["title"], body=payload["body"][:200], url=push_url, data=payload)

        env = env_ctx.get()
        if env is not None:
            env.after_commit(_deliver)
        else:
            await _deliver()

        return notified_contact_ids

    async def set_notified_contacts_from_email(self, model, document, sender_email):
        """
        Set the notified_contacts to followers of the document excluding the contact with the same email as 'sender_email'.

        :param model: The model of the document (e.g., sale.order).
        :param document: The document ID to fetch followers for.
        :param sender_email: The sender's email address to exclude from the notified contacts.
        """
        # Fetch followers of the document (the record's navigable `followers` M2M)
        followers = await self.record_followers(model, document)

        # Every follower except the sender — and except anyone who chose "Never" for this
        # record, who must not find an emailed reply in their inbox any more than a posted one.
        audience = [c for c in followers if c and c.email != sender_email]
        preferences = await get_model("NotificationPreference").for_contacts(audience, model, document)
        notified_contact_ids = [c.id for c in audience if preferences[c.id][1] != "Never"]

        # Update the message with notified_contacts using command array format
        if notified_contact_ids:
            await self.update(notified_contacts=[["link", cid] for cid in notified_contact_ids])

    async def notify_record_followers(self):
        """Route an already-created message into everyone's notification inbox.

        **For CORRESPONDENCE only — a person addressing people.** Every follower gets an
        inbox row, a websocket toast and a Web Push, so on a record with a hundred
        followers that is a hundred of each. The bar is "would these people want to be
        interrupted by this?": a customer's portal reply, a live-chat message, an outbound
        agent reply — yes. A document the system filed on the record (a generated label, a
        report, an audit note) — no: post it with `create_message(..., send=False)`, which
        still live-appends to anyone viewing the record without telling anybody.

        This is not the method that makes a message *visible* on a record. `create_message`
        already does that for everyone with it open.

        The authored-message analogue of `set_notified_contacts_from_email`: resolve the
        record's followers (∪ any @mentions in the body), run them through
        `set_notified_contacts` (preferences + WS push + Web Push), then link the result into
        `notified_contacts`. Reply paths that build a *bare* `Message.create` (portal reply,
        live-chat visitor message/attachment, helpdesk outbound email) call this so the message
        actually enters everyone's badge / popover / feed — otherwise it's created with no
        `notified_contacts` and is invisible to the inbox. The external party (customer/vendor)
        is reached because it is a follower (declared via `_follow_fields`).
        """
        if not self.model or not self.document:
            return []
        await self.fetch_related("author")
        audience = await self.record_followers(self.model, self.document)
        for mentioned in await parse_mentions(self.content or ""):
            if mentioned not in audience:
                audience.append(mentioned)
        if not audience:
            return []
        notified_ids = await self.set_notified_contacts(
            self, audience, self.author, self.model, self.document
        )
        if notified_ids:
            await self.update(notified_contacts=[["link", cid] for cid in notified_ids])
        return notified_ids


class FkMessageContact(Model):
    contact = ManyToOne(
        "Contact",
        related_name="contact_messages",
        on_delete="CASCADE",
    )
    message = ManyToOne(
        "Message",
        related_name="message_contacts",
        on_delete="CASCADE",
    )


class FkMessageNotifiedContact(Model):
    contact = ManyToOne(
        "Contact",
        related_name="contact_notified_messages",
        on_delete="CASCADE",
    )
    message = ManyToOne(
        "Message",
        related_name="message_notified_contacts",
        on_delete="CASCADE",
    )
    # Per-recipient read state — this junction IS the per-user notification inbox (one row per
    # notified contact per message). Unread for a contact = their rows here with read=False.
    # Read state is per-RECIPIENT and lives only here. Message itself once carried a `read`
    # boolean too — one flag for the whole message, so marking it read marked it read for
    # everyone. Nothing ever set it or queried it; it was removed rather than left as a
    # plausible-looking column for an unread badge to be built on by mistake.
    read = Boolean(default=False, index=True, description="Read by Recipient")


class FkMessageUser(Model):
    user = ManyToOne(
        "User",
        related_name="user_starred_messages",
        on_delete="CASCADE",
    )
    message = ManyToOne(
        "Message",
        related_name="message_starred_users",
        on_delete="CASCADE",
    )
    starred = Boolean(description="Starred")
    archived = Boolean(description="Archived")


def _is_workspace_admin() -> bool:
    """Whether the user acting right now administers the workspace (core_admin)."""
    env = env_ctx.get()
    if env is None or not env.user_id:
        return False
    entry = env.user_registry.get(env.user_id) or {}
    return "core_admin" in (entry.get("group_names") or [])


# A mention in a chat message is the span the composer's mention picker draws, carrying the
# USER id — kept as the span (not rewritten to a token) because the message is shown as the
# HTML it was written in, and the span is what reads as "@Ana" there.
_MENTION_SPAN_RE = re.compile(r"<span[^>]*\bdata-mention\b[^>]*\bdata-id=\"(\d+)\"")


def mentioned_user_ids(content: str) -> list:
    """User ids a chat message mentions, in order, without repeats."""
    if not content:
        return []
    ids = [int(m) for m in _MENTION_SPAN_RE.findall(content)]
    ids += [int(m) for m in re.findall(r"@\[(\d+)\]", content)]
    return list(dict.fromkeys(ids))


# What a channel's settings say about who may change them. Anyone in the channel may name it
# and describe it (the topic is the room's, like in any chat tool); WHO manages it, whether it
# exists, and who is in it by default are the owner's call.
_CHANNEL_MANAGED_FIELDS = frozenset({"owner", "is_archived", "auto_join"})
# Fixed at birth: a DM does not turn into a room, a room does not turn into a DM, and the pair
# key is what makes "one DM per pair" true.
_CHANNEL_FIXED_FIELDS = frozenset({"kind", "dm_key"})


class Channel(Model):
    """A chat conversation: a Public/Private channel or a Direct (DM) channel. A chat
    message is an ordinary `Message` with `channel` set (no separate message table)."""

    _verbose_name = "Channel"
    _order_by = ["last_message_at DESC", "name ASC"]
    name = Char(max_length=255, description="Channel Name")
    kind = Selection(
        choices=["Public", "Private", "Direct"],
        default="Public",
        max_length=20,
        description="Kind",
    )
    description = Char(max_length=500, description="Description")
    members = ManyToMany(
        "User",
        related_name="chat_channels",
        through="ChannelMember",
        description="Members",
    )
    created_by = ManyToOne(
        "User",
        related_name="created_channels",
        on_delete="SET NULL",
        description="Created By",
    )
    owner = ManyToOne(
        "User",
        related_name="owned_channels",
        on_delete="SET NULL",
        description="Owner",
        hint="Archives the channel and removes members. Passes to the longest-standing member when the owner leaves; workspace administrators can always manage it.",
    )
    is_archived = Boolean(default=False, description="Archived")
    auto_join = Boolean(
        default=False,
        description="Everyone",
        hint="Every staff account is a member of this channel, including accounts created later.",
    )
    last_message_at = Datetime(description="Last Message At")
    # "<lower user id>:<higher user id>" on a Direct channel, empty on every other kind. The
    # unique index is what makes "a pair has exactly one DM" true in the database, not only in
    # the method that usually creates one.
    dm_key = Char(
        max_length=64,
        unique=True,
        description="Direct Message Pair",
        hint="Set on a direct message only: the two people it is between.",
    )

    async def create(cls, records):
        for record in records:
            # DEFAULT: whoever made a channel manages it unless the caller named someone.
            if not record.get("owner") and record.get("created_by"):
                record["owner"] = record["created_by"]
        channels = await super().create(records)
        # A channel that everyone belongs to has to pick up the people who are already
        # here, not only the ones who arrive after it. The other half of the pair lives in
        # `User.create`; between them the membership holds whichever order the two happen
        # in — which matters because a workspace seeds its channels before its first real
        # account exists (the admin is created after the module data is imported).
        for channel in channels:
            if channel.auto_join:
                await channel.sync_auto_join_members()
        return channels

    async def update(cls, records, **vals):
        """Who may change what — see `_CHANNEL_MANAGED_FIELDS` / `_CHANNEL_FIXED_FIELDS`.

        The record rule already limits writing a channel to its members; this narrows the
        few settings that are not every member's to decide. Engine and system work runs
        elevated and is not asked."""
        if not elevate_ctx.get():
            fixed = vals.keys() & _CHANNEL_FIXED_FIELDS
            if fixed:
                raise UserError(t("A conversation's kind cannot be changed after it is created."))
            if vals.keys() & _CHANNEL_MANAGED_FIELDS:
                for record in records:
                    if not await record.can_manage():
                        raise AccessError(t("Only the channel's owner or an administrator can change that."))
        result = await super().update(records, **vals)
        # Turning "Everyone" on brings in the people already here; `User.create` adds the
        # ones who arrive later. Turning it off leaves the members where they are.
        if vals.get("auto_join"):
            for record in records:
                await record.sync_auto_join_members()
        return result

    async def can_manage(self) -> bool:
        """Whether the acting user may archive this channel and remove its members."""
        if elevate_ctx.get() or _is_workspace_admin():
            return True
        env = env_ctx.get()
        return bool(env and env.user_id and self.owner_id == env.user_id)

    async def is_member(self, user) -> bool:
        user_id = user if isinstance(user, int) else user.id
        return bool(await get_model("ChannelMember").filter(channel=self.id, user=user_id).count())

    async def sync_auto_join_members(self):
        """Add every staff account that is not a member of this channel yet."""
        Member = get_model("ChannelMember")
        with elevate():
            user_ids = await staff_user_ids()
            if not user_ids:
                return
            existing = set(
                await Member.filter(channel=self.id, user__id__in=list(user_ids))
                .values_list("user", flat=True)
                .all()
            )
            missing = [uid for uid in user_ids if uid not in existing]
            if missing:
                await Member.create([{"channel": self.id, "user": uid} for uid in missing])

    async def join_new_users(cls, users):
        """Put newly created staff accounts into every "Everyone" channel."""
        user_ids = [u.id for u in users if u.id is not None]
        if not user_ids:
            return
        with elevate():
            channels = await cls.filter(auto_join=True, is_archived=False).all()
            if not channels:
                return
            staff = set(await staff_user_ids(user_ids))
            Member = get_model("ChannelMember")
            rows = []
            for channel in channels:
                existing = set(
                    await Member.filter(channel=channel.id, user__id__in=list(staff))
                    .values_list("user", flat=True)
                    .all()
                )
                rows += [
                    {"channel": channel.id, "user": uid} for uid in staff if uid not in existing
                ]
            if rows:
                await Member.create(rows)

    # ---- membership ------------------------------------------------------------------

    async def add_members(self, user_ids) -> list:
        """Add colleagues to this channel. Returns the ids actually added.

        Only staff can be in a chat channel — the same predicate as the Everyone channels
        (`staff_user_ids`): a customer's portal login or an integration's service account is
        refused by name, not quietly seated in a conversation it can never open."""
        if self.kind == "Direct":
            raise UserError(t("A direct message can't take new members — start a channel instead."))
        requested = list(dict.fromkeys(int(uid) for uid in user_ids or []))
        if not requested:
            return []
        staff = set(await staff_user_ids(limit_to=requested))
        refused = [uid for uid in requested if uid not in staff]
        if refused:
            with elevate():
                names = await get_model("User").filter(id__in=refused).values_list("name", flat=True).all()
            raise UserError(
                t("Only colleagues can be added to a channel: {names}.",
                  names=summarize_list(names or [str(uid) for uid in refused]))
            )
        Member = get_model("ChannelMember")
        existing = set(await Member.filter(channel=self.id).values_list("user", flat=True).all())
        to_add = [uid for uid in requested if uid not in existing]
        if to_add:
            await Member.create([{"channel": self.id, "user": uid} for uid in to_add])
            self._announce_membership(to_add)
        return to_add

    async def remove_member(self, user_id: int):
        """Remove someone else from this channel — the owner's or an administrator's call.
        Removing yourself is `leave`."""
        env = env_ctx.get()
        if env and user_id == env.user_id:
            return await self.leave(user_id)
        if self.kind == "Direct":
            raise UserError(t("A direct message has no removable members."))
        if not await self.can_manage():
            raise AccessError(t("Only the channel's owner or an administrator can remove people."))
        membership = await get_model("ChannelMember").filter(channel=self.id, user=user_id).first()
        if membership:
            await membership.delete()
            self._announce_membership([user_id], removed=True)

    async def leave(self, user):
        """Take a user out of this channel. Ownership passes to the longest-standing member
        when the owner leaves, so a channel is never left with nobody able to manage it; a
        Private channel its last member leaves is archived, since no one can open it again."""
        user_id = user if isinstance(user, int) else user.id
        Member = get_model("ChannelMember")
        membership = await Member.filter(channel=self.id, user=user_id).first()
        if not membership:
            return
        await membership.delete()
        with elevate():
            remaining = await Member.filter(channel=self.id).order_by("id ASC").all()
            if self.owner_id == user_id:
                await self.update(owner=remaining[0].user_id if remaining else None)
            if not remaining and self.kind == "Private":
                await self.update(is_archived=True)

    def _announce_membership(self, user_ids, removed=False):
        """Tell the people concerned, once the change is committed, that their channel list
        changed — a colleague added to a channel sees it appear without reloading."""
        channel_id = self.id
        event = "channel_removed" if removed else "channel_added"

        async def _send():
            from fullfinity.engine.websocket import notify_users

            await notify_users(user_ids, {"event": event, "channel_id": channel_id})

        env = env_ctx.get()
        if env is not None:
            env.after_commit(_send)

    # ---- messages --------------------------------------------------------------------

    async def post(self, user, content, parent=None, attachment_ids=None, everyone=False, notice=None):
        """Post a chat message to this channel as `user`. Returns the Message.

        Posting is for members: a Public channel can be READ before joining (that is how
        people find one), but speaking in it is joining it. A reply always hangs off the
        thread's top message — threads are one level deep — and must belong to this channel.
        """
        if self.is_archived:
            raise UserError(t("This channel is archived."))
        if not await self.is_member(user):
            raise AccessError(t("Join this channel to post in it."))
        Message = get_model("Message")
        if parent is not None:
            if parent.channel_id != self.id:
                raise UserError(t("That reply belongs to another conversation."))
            if parent.parent_id:
                parent = await Message.filter(id=parent.parent_id).first()
        attachments = await self._own_uploads(user, attachment_ids or [])
        await user.fetch_related("contact")
        author = user.contact
        mentioned = await self._mentioned_members(content)
        vals = {
            "content": content,
            "channel": self.id,
            "author": author.id if author else None,
            "message_type": "Message",
            "parent": parent.id if parent is not None else None,
        }
        if attachments:
            vals["attachments"] = [["link", [a.id for a in attachments]]]
        msg = (await Message.create(**vals))[0]
        if mentioned:
            # The mention lands in each person's Mentions feed and bell like a mention on a
            # record does; reading the channel clears it (see `mark_read`).
            contact_ids = [
                c for c in await get_model("User").filter(id__in=mentioned).values_list("contact", flat=True).all() if c
            ]
            if contact_ids:
                await msg.update(notified_contacts=[["link", contact_ids]])
        with elevate():
            # System-kept: when the conversation last moved. Any member's post moves it.
            await self.update(last_message_at=utc_now())
        if parent is None:
            # Posting is reading: what you just wrote, and everything above it, is not
            # unread for you.
            await self.mark_read(user, message=msg)
        await self._notify_away(user, msg, parent, mentioned, everyone=everyone, notice=notice)
        return msg

    async def _own_uploads(self, user, attachment_ids):
        """The attachments a message may carry: files this user uploaded to this channel
        that no message holds yet. Anything else named is refused, not silently dropped."""
        ids = list(dict.fromkeys(int(a) for a in attachment_ids))
        if not ids:
            return []
        rows = await get_model("Attachment").filter(id__in=ids, model="Channel", record=self.id).all()
        owned = {a.id: a for a in rows if a.created_by_id == user.id}
        taken = set(
            await get_model("FkMessageAttachment").filter(attachment__in=list(owned)).values_list("attachment", flat=True).all()
        ) if owned else set()
        if len(owned) != len(ids) or taken:
            raise UserError(t("Attach files by uploading them to this conversation."))
        return [owned[i] for i in ids]

    async def _mentioned_members(self, content) -> list:
        """The members of this channel a message mentions — a mention of someone outside it
        would tell them about a conversation they cannot read."""
        ids = mentioned_user_ids(content)
        if not ids:
            return []
        members = set(
            await get_model("ChannelMember").filter(channel=self.id, user__in=ids).values_list("user", flat=True).all()
        )
        return [uid for uid in ids if uid in members]

    async def _notify_away(self, user, msg, parent, mentioned, everyone=False, notice=None):
        """Reach the people a message is FOR when they are not looking at it: the other side
        of a direct message, anyone it mentions, and the people already in a thread it
        replies to — or, for a message `everyone` must hear about now (a call starting), every
        member. A muted channel only reaches you by mentioning you. Delivered after the
        commit, as a toast + bell refresh in any open tab and a Web Push to any device.
        `notice` ({title, body}) words it when the message itself is not the news."""
        Member = get_model("ChannelMember")
        audience = set(mentioned)
        if self.kind == "Direct" or everyone:
            audience |= set(await Member.filter(channel=self.id, is_muted=False).values_list("user", flat=True).all())
        if parent is not None:
            Message = get_model("Message")
            thread_authors = set(
                await Message.filter(Q(id=parent.id) | Q(parent=parent.id)).values_list("author", flat=True).all()
            )
            thread_authors.discard(None)
            if thread_authors:
                participants = await get_model("User").filter(contact__in=list(thread_authors)).values_list("id", flat=True).all()
                unmuted = set(
                    await Member.filter(channel=self.id, user__in=participants, is_muted=False).values_list("user", flat=True).all()
                )
                audience |= unmuted
        audience.discard(user.id)
        if not audience:
            return
        title = user.name if self.kind == "Direct" else f"{user.name} · #{self.name}"
        body = text_preview(msg.content) or t("Sent an attachment")
        if notice:
            title, body = notice.get("title") or title, notice.get("body") or body
        payload = {"kind": "chat", "channel_id": self.id, "message_id": msg.id, "title": title, "body": body[:140]}
        recipients = sorted(audience)

        async def _deliver():
            from fullfinity.engine.websocket import send_activity_update
            from fullfinity.engine.push import send_push

            for uid in recipients:
                await send_activity_update(uid, payload)
                await send_push(uid, title=title, body=body[:200], url=f"/app?chat={self.id}", data=payload)

        env_ctx.get().after_commit(_deliver)

    # ---- calls -----------------------------------------------------------------------
    #
    # Chat makes no calls of its own. An app that provides video meetings answers for them by
    # extending Channel: `calls_available` says yes (passing other answers on to super()), and
    # `start_call` makes a room and hands its link to `announce_call`. The conversation
    # screen offers "Start call" exactly when `calls_available` says so — chat never depends
    # on, or names, the app that answers.

    async def calls_available(cls, user) -> bool:
        """Whether `user` can start a video call in a conversation. False until an app that
        provides calls says otherwise."""
        return False

    async def start_call(self, user):
        """Start a video call in this conversation and announce it. Returns the posted
        Message. Answered by the app that provides calls (see `calls_available`)."""
        raise UserError(t("Video calls aren't available. Install the Meetings app to start one."))

    async def announce_call(self, user, link: str):
        """Post a call that has started into this conversation, and reach every member who is
        not looking — a call is for everyone in it, now.

        The message holds only the link (marked as a call), so each reader's screen draws the
        call card in their own language, and anything that shows plain text shows the link.
        """
        from html import escape

        if not link:
            raise UserError(t("The call has no link to join."))
        safe = escape(link, quote=True)
        content = f'<p><a href="{safe}" data-call-join="">{safe}</a></p>'
        return await self.post(
            user,
            content,
            everyone=True,
            notice={
                "title": t("{name} started a video call", name=user.name),
                "body": self.name if self.kind != "Direct" else t("Join from the conversation"),
            },
        )

    async def history(self, limit=50, before_id=None):
        """Recent top-level messages (thread replies live under their root), newest first,
        paginated by an id cursor."""
        Message = get_model("Message")
        q = Q(channel=self) & Q(parent__isnull=True)
        if before_id:
            q = q & Q(id__lt=before_id)
        return await Message.filter(q).order_by("id DESC").limit(limit).all()

    async def thread(self, root):
        """A thread's replies, oldest first."""
        return await get_model("Message").filter(channel=self, parent=root.id).order_by("id ASC").all()

    async def unread_count(self, user):
        """Top-level messages newer than this member's last_read marker (never a stored
        counter that can drift). Thread replies reach their participants as notifications
        instead, so a reply in a thread you are not part of never marks a channel unread."""
        Member = get_model("ChannelMember")
        member = await Member.filter(channel=self, user=user).first()
        q = Q(channel=self) & Q(parent__isnull=True)
        if member and member.last_read_message_id:
            q = q & Q(id__gt=member.last_read_message_id)
        return await get_model("Message").filter(q).count()

    async def mark_read(self, user, message=None):
        """Move this member's read marker up to `message` (the newest one when omitted).

        Only forward, and only to a message of this channel: a late or foreign id must not
        make read messages unread again. Mentions of the reader up to the marker are cleared
        from their bell at the same time — the channel is where they were read."""
        Member = get_model("ChannelMember")
        Message = get_model("Message")
        member = await Member.filter(channel=self, user=user).first()
        if not member:
            return
        if message is None:
            message = await Message.filter(channel=self, parent__isnull=True).order_by("id DESC").first()
        elif message.channel_id != self.id:
            raise UserError(t("That message belongs to another conversation."))
        if not message:
            return
        if not member.last_read_message_id or member.last_read_message_id < message.id:
            await member.update(last_read_message=message.id)
        user_id = user if isinstance(user, int) else user.id
        contact_id = await get_model("User").filter(id=user_id).values_list("contact", flat=True).first()
        if contact_id:
            Notified = get_model("FkMessageNotifiedContact")
            rows = await Notified.filter(
                contact=contact_id, read=False, message__channel=self.id, message__id__lte=message.id
            ).all()
            if rows:
                await Notified.update(rows, read=True)

    async def get_or_create_dm(cls, user_a, user_b):
        """The one Direct channel between two people — or a person's own notes, when both
        are the same user. Keyed by the pair, so concurrent callers (and a later import) all
        land on the same row: `get_or_create` serialises the creators, and the unique
        `dm_key` refuses a second row however it would be written."""
        a = user_a if isinstance(user_a, int) else user_a.id
        b = user_b if isinstance(user_b, int) else user_b.id
        if b not in set(await staff_user_ids(limit_to=[b])):
            raise UserError(t("Direct messages are between colleagues."))
        low, high = sorted((a, b))
        with elevate():
            channel, created = await cls.get_or_create(
                dm_key=f"{low}:{high}",
                defaults={"kind": "Direct", "created_by": a},
            )
            if created:
                Member = get_model("ChannelMember")
                await Member.create([{"channel": channel.id, "user": uid} for uid in dict.fromkeys((a, b))])
        if created and a != b:
            channel._announce_membership([b])
        return channel


class ChannelMember(Model):
    _verbose_name = "Channel Member"
    _name_field = "user"

    channel = ManyToOne("Channel", related_name="channel_members", on_delete="CASCADE", index=True)
    user = ManyToOne("User", related_name="channel_memberships", on_delete="CASCADE", index=True)
    last_read_message = ManyToOne("Message", related_name="read_markers", on_delete="SET NULL")
    is_muted = Boolean(
        default=False,
        description="Muted",
        hint="New messages don't mark the channel unread or notify you; mentions of you still do.",
    )


class MessageReaction(Model):
    """One person's emoji on one chat message."""

    _verbose_name = "Message Reaction"
    _unique_together = [("message", "user", "emoji")]

    message = ManyToOne("Message", related_name="reactions", on_delete="CASCADE", index=True, required=True)
    user = ManyToOne("User", related_name="message_reactions", on_delete="CASCADE", required=True, searchable=True)
    emoji = Char(max_length=32, required=True, description="Emoji")


class FkMessageAttachment(Model):
    message = ManyToOne("Message", related_name="message_attachments", on_delete="CASCADE")
    attachment = ManyToOne("Attachment", related_name="attachment_messages", on_delete="CASCADE")
