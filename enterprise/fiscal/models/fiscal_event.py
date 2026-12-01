# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The event log — what happened to the till, in order, unalterably.

Several regimes ask for more than a chain over sales: they want the *events* around them —
when a session opened and closed, when a document was voided, when the software changed. Spain
names an event registry explicitly.

Chained the same way as `FiscalRecord`, for the same reason: a log whose middle can be
rewritten answers nothing. Kept as its own model rather than rows on the sale chain because an
event is not a document — it has no number, no total, and no series.
"""
import hashlib
import json

from datetime import datetime

from fullfinity.engine.base import *


class FiscalEvent(Model):
    _verbose_name = "Fiscal Event"
    _name_field = "kind"
    _order_by = ["id ASC"]

    # Append-only, for the same reason as the record chain.
    _controlled_edits = [{"exclusions": [], "condition": "Q(id__gt=0)"}]

    kind = Selection(
        # Readable values; a country module widens this with `_selection_add` for the events
        # its authority names.
        choices=[
            "Session Opened",
            "Session Closed",
            "Sale Recorded",
            "Sale Refunded",
            "Cash Movement",
            "Chain Verified",
        ],
        max_length=40,
        required=True,
        description="Event",
    )
    detail = Text(description="Detail")
    company = ManyToOne(
        "Company", related_name="pos_fiscal_events", required=True,
        on_delete="CASCADE", description="Company",
    )
    occurred_at = Datetime(required=True, description="Occurred At")
    actor = ManyToOne(
        "User", related_name="pos_fiscal_events", on_delete="SET NULL", description="User",
    )
    previous_digest = Char(max_length=128, description="Previous Digest")
    digest = Char(max_length=128, required=True, description="Digest")

    async def _digest_for(cls, payload, previous_digest):
        material = f"{previous_digest or ''}{payload}".encode("utf-8")
        return hashlib.sha256(material).hexdigest()

    async def record(cls, kind, company_id, detail=None, register_id=None):
        """Append an event. Returns None when the company is not fiscalized, so callers can
        log unconditionally without asking first."""
        # Appended by the system on the caller's behalf (the actor is still recorded) —
        # same reason `FiscalRecord.mint` elevates.
        with elevate():
            if not company_id:
                return None
            Series = get_model("FiscalSeries")
            if not await Series.resolve(company_id, "Sale"):
                return None  # not fiscalized — nothing to keep a registry for

            env = env_ctx.get()
            occurred_at = utc_now()
            previous = await cls.filter(company=company_id).order_by("id DESC").first()
            payload = json.dumps(
                {
                    "kind": kind,
                    "at": occurred_at.isoformat(timespec="seconds"),
                    "register": register_id or 0,
                    "detail": detail or "",
                },
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            )
            vals = dict(
                kind=kind,
                detail=detail,
                company=company_id,
                occurred_at=occurred_at,
                actor=env.user_id if env else None,
                previous_digest=previous.digest if previous else None,
                digest=await cls._digest_for(payload, previous.digest if previous else None),
            )
            # `register_id` is already inside the digested payload, so the chain records WHICH
            # till regardless. Storing it as a column is a POS concern — this module has no
            # registers — so `pos_fiscal` contributes that through here.
            vals.update(await cls._event_columns(register_id))
            created = await cls.create(**vals)
            return created[0]

    async def _event_columns(cls, register_id):
        """Seam: extra stored columns for an event. Base stores none."""
        return {}
