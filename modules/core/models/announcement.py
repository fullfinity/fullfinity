# SPDX-License-Identifier: Apache-2.0
"""Announcements from Fullfinity: a release, an event — one line and a button under the header.

They are written on fullfinity.com and published there as one public file. Once a day each
database downloads it (`cron_sync`) and keeps the announcements meant for the kind of server it
runs on — our cloud, a Deploy server, or one a customer runs themselves. The download is a plain
GET: nothing about this installation is sent, and every choice is made here, from the file.

Rows are a local copy of what fullfinity.com currently publishes, so the sync replaces them:
one withdrawn or edited there is withdrawn or edited here on the next run. The only thing this
side adds is who has dismissed each one, which is why it is stored at all rather than read from
a cache.

A copy of a database, and a server set up as a test environment, do not download (`is_live`):
the copy shows what it had when it was made, which is the least surprising thing for it to do.
"""

from datetime import datetime, timezone

import httpx

from fullfinity.engine.base import *
from fullfinity.engine.config import get_config
from fullfinity.engine.environment import is_live
from fullfinity.engine.logging import logger
from fullfinity.engine.vendor_service import base_url
from fullfinity.engine.workspace import saas_mode

# Where fullfinity.com publishes them, below the vendor service's base URL.
ANNOUNCEMENTS_PATH = "/announcements.json"

# The audiences an announcement can be meant for — the same three words fullfinity.com writes.
SAAS = "SaaS"
DEPLOY = "Deploy"
SELF_HOSTED = "Self-Hosted"
AUDIENCES = (SAAS, DEPLOY, SELF_HOSTED)


def server_audience() -> str:
    """Which kind of server this is: one of our cloud pool nodes, a Deploy server we manage for a
    customer, or one the customer runs themselves. Decided by how the server was set up — our
    provisioning writes FULLFINITY_SAAS on a cloud node and DEPLOY_ROLE=dedicated on a Deploy
    server; a self-hosted server has neither."""
    if saas_mode():
        return SAAS
    if get_config("DEPLOY_ROLE", "") == "dedicated":
        return DEPLOY
    return SELF_HOSTED


def _parse_moment(value):
    """An ISO 8601 moment from the file, as naive UTC (how Datetime fields are stored), or None."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def _text(value, limit):
    return str(value or "").strip()[:limit]


def _translations(entry):
    """The per-language message and button label, kept only for the two fields that have them
    and only as `{field: {language: text}}` of strings."""
    raw = entry.get("translations")
    if not isinstance(raw, dict):
        return {}
    clean = {}
    for field, limit in (("message", 255), ("button_label", 60)):
        per_language = raw.get(field)
        if not isinstance(per_language, dict):
            continue
        texts = {str(lang): _text(text, limit) for lang, text in per_language.items()
                 if isinstance(text, str) and text.strip()}
        if texts:
            clean[field] = texts
    return clean


class Announcement(Model):
    _verbose_name = "Announcement"
    _name_field = "message"
    _order_by = ["starts_at DESC", "id DESC"]

    uid = Char(max_length=64, required=True, unique=True, description="Reference")
    message = Char(max_length=255, required=True, translate=True, description="Message")
    button_label = Char(max_length=60, translate=True, description="Button")
    button_url = Char(url=True, max_length=500, description="Button Link")
    starts_at = Datetime(description="Shown From")
    ends_at = Datetime(description="Shown Until")
    dismissed_by = ManyToMany("User", related_name="dismissed_announcements", through="FkAnnouncementUser",
                              description="Dismissed By")

    async def cron_sync(cls):
        """Daily: replace the local copy with what fullfinity.com publishes for this kind of server.
        Unreachable, or an answer that is not the file: keep what is here and try again tomorrow."""
        if not await is_live():
            return
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.get(base_url() + ANNOUNCEMENTS_PATH)
            data = response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError) as exc:
            logger.info(f"Announcements were not downloaded: {exc}")
            return
        if not isinstance(data, dict) or not isinstance(data.get("announcements"), list):
            return
        await cls.replace_with(data["announcements"], server_audience())

    async def replace_with(cls, entries, audience):
        """Make the local copy exactly `entries` that are meant for `audience`: create the new
        ones, update the rest (keeping who dismissed them), delete the withdrawn."""
        wanted = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            uid = _text(entry.get("id"), 64)
            message = _text(entry.get("message"), 255)
            audiences = entry.get("audiences")
            if not uid or not message or not isinstance(audiences, list) or audience not in audiences:
                continue
            wanted[uid] = {
                "message": message,
                "button_label": _text(entry.get("button_label"), 60) or None,
                "button_url": _text(entry.get("button_url"), 500) or None,
                "starts_at": _parse_moment(entry.get("starts_at")),
                "ends_at": _parse_moment(entry.get("ends_at")),
                "translations": _translations(entry),
            }

        with elevate():
            existing = await cls.filter().all()
            withdrawn = [record for record in existing if record.uid not in wanted]
            if withdrawn:
                await cls.delete(withdrawn)
            for record in existing:
                if record.uid in wanted:
                    await record.update(**wanted.pop(record.uid))
            if wanted:
                await cls.create([{"uid": uid, **vals} for uid, vals in wanted.items()])

    async def shown_to(cls, user_id):
        """The announcement the shell shows this person now, in their language — the newest one
        that has started, has not ended, and they have not dismissed — or None."""
        now = utc_now()
        with elevate():
            record = await cls.filter(
                (Q(starts_at__isnull=True) | Q(starts_at__lte=now))
                & (Q(ends_at__isnull=True) | Q(ends_at__gt=now))
                & ~Q(dismissed_by__id=user_id)
            ).first()
        if record is None:
            return None
        return {
            "id": record.id,
            "message": record.translated("message"),
            "button_label": record.translated("button_label") if record.button_label else None,
            "button_url": record.button_url or None,
        }

    async def dismiss_for(cls, announcement_id, user_id):
        """This person closed it: it is not shown to them again. Anyone signed in may dismiss
        any announcement for themselves, and only for themselves."""
        with elevate():
            record = await cls.filter(id=announcement_id).first()
            if record is not None:
                await record.update(dismissed_by=[["link", [user_id]]])
