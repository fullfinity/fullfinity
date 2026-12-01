# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from datetime import datetime

from fullfinity.engine.phone import canonical_international


class SuppressionList(Model):
    """Global do-not-contact list — the one-click-unsubscribe target and the hard-bounce
    graveyard. Consent is a first-class model here, not a boolean on Contact: an address
    (or phone) on this list is dropped from *every* campaign's recipients by
    ``Campaign._resolve_recipients``, regardless of list membership.

    Keyed by normalised lowercase email (and, for the phone channels, ``phone``) so the
    resolver can filter with a cheap indexed lookup.
    """

    _verbose_name = "Suppressed Contact"
    _name_field = "email"
    _order_by = ["suppressed_at DESC"]

    email = Char(max_length=255, index=True, description="Email")
    phone = Char(max_length=64, index=True, phone=True, description="Phone")
    active = Boolean(default=True, description="Active")
    reason = Char(max_length=255, description="Reason")
    suppressed_at = Datetime(default=lambda self: utc_now(), description="Suppressed At")

    async def suppress_email(cls, email: str, reason: str = "Unsubscribed"):
        """Idempotently add an email to the suppression list (normalised lowercase)."""
        if not email:
            return None
        norm = email.strip().lower()
        existing = await cls.filter(email=norm).first()
        if existing:
            if not existing.active:
                await existing.update(active=True, reason=reason, suppressed_at=utc_now())
            return existing
        return (await cls.create(email=norm, active=True, reason=reason))[0]

    async def record_bounce(cls, email: str):
        """A campaign email to ``email`` bounced: suppress the address once it has bounced
        as often as the Campaigns setting allows (Auto-suppress Hard Bounces + Bounce
        Threshold). Counted from the recipient ledger, so every campaign's bounces add up."""
        if not email:
            return None
        Configuration = get_model("Configuration")
        if not await Configuration.get_config("campaign_auto_suppress_bounce"):
            return None
        threshold = max(await Configuration.get_config("campaign_bounce_threshold") or 1, 1)
        norm = email.strip().lower()
        bounces = await get_model("CampaignRecipient").filter(email=norm, bounced=True).count()
        if bounces < threshold:
            return None
        return await cls.suppress_email(norm, reason="Hard bounce")

    async def suppress_phone(cls, phone: str, reason: str = "Unsubscribed"):
        if not phone:
            return None
        existing = await cls.filter(phone=phone).first()
        if existing:
            if not existing.active:
                await existing.update(active=True, reason=reason, suppressed_at=utc_now())
            return existing
        return (await cls.create(phone=phone, active=True, reason=reason))[0]

    async def suppressed_emails(cls, emails: list) -> set:
        """Return the subset of ``emails`` (normalised) that are actively suppressed —
        one indexed query, used by the recipient resolver."""
        norm = {e.strip().lower() for e in emails if e}
        if not norm:
            return set()
        rows = await cls.filter(Q(active=True) & Q(email__in=list(norm))).all()
        return {r.email for r in rows if r.email}

    async def suppressed_phones(cls, phones: list) -> set:
        """The subset of ``phones`` that are actively suppressed, in the caller's own
        spelling — the phone-channel analogue of ``suppressed_emails`` (used by the
        campaign_messaging bridge's resolver).

        Compared in the stored form: ``phone`` is a phone field, so the lookup and every
        stored opt-out are E.164, and an opt-out typed "+1 (415) 555-0112" suppresses a
        recipient stored as "+14155550112". Comparing raw text missed exactly that."""
        wanted = [p for p in phones if p]
        if not wanted:
            return set()
        rows = await cls.filter(Q(active=True) & Q(phone__in=wanted)).all()
        stored = {r.phone for r in rows if r.phone}
        return {p for p in wanted if canonical_international(p) in stored}
