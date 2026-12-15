# SPDX-License-Identifier: Apache-2.0
"""How a mention is stored in a message body, and how one is read back out.

One file holds both sides of the format — the chip `mention_chip` writes and the readers
(`mentioned_user_ids`, `parse_mentions`) that find it again — so the two cannot drift apart.
A helper, not a model method: the chip is the exact HTML the editors draw a mention from, so
a module that changed it would only produce mentions nothing can read.
"""
import re

from fullfinity.engine.base import *


# A whole mention chip, for taking it out of the text (see parse_mentions).
_MENTION_CHIP_RE = re.compile(r"<span[^>]*\bdata-mention\b[^>]*>.*?</span>", re.S)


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


async def mention_chip(user_id: int) -> str:
    """The stored form of a mention of this user: the chip the editors draw."""
    from html import escape

    with elevate():
        name = await get_model("User").filter(id=user_id).values_list("name", flat=True).first()
    return f'<span data-mention="" data-id="{int(user_id)}">@{escape(name or str(user_id))}</span>'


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
