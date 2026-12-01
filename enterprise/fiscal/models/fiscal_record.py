# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The fiscal chain — one immutable record per completed document.

Every regime this module serves asks the same structural question: *can you show that this
sale existed, in this order, unaltered?* The answer is a chain — each record digests its own
canonical payload together with the previous record's digest, so changing anything about an
earlier sale invalidates every record after it.

What differs per country is only the CONTENT of three steps, and each is a seam:

  ``_canonical_payload``  what exactly is hashed, and in what order
  ``_digest``             the hash function and how the previous link is folded in
  ``_sign``               the signature, where the authority requires one

The base implements all three in a defensible generic form so the chain works, and is tested,
before any country module exists. A country module overrides what its authority prescribes and
inherits the rest — it should not have to re-derive "hash the previous digest in".

**Records are append-only.** `_controlled_edits` locks every field once written, because a
chain whose links can be edited proves nothing.
"""
import hashlib
import json

from datetime import datetime

from fullfinity.engine.base import *


class FiscalRecord(Model):
    _verbose_name = "Fiscal Record"
    _name_field = "document_number"
    _track = True
    _order_by = ["id ASC"]

    # A chain link that can be edited is not a chain link. Nothing here is user-maintained:
    # every field is written once, by the code that mints the record.
    _controlled_edits = [{"exclusions": [], "condition": "Q(id__gt=0)"}]

    series = ManyToOne(
        "FiscalSeries", related_name="records", required=True,
        on_delete="RESTRICT", description="Series",
    )
    sequence_number = Integer(required=True, description="Number", hint="Ordinal within the series.")
    document_number = Char(max_length=80, required=True, description="Document Number")
    document_model = Char(max_length=80, required=True, description="Document Model")
    document_id = Integer(nullable=True, required=True, description="Document")
    company = ManyToOne(
        "Company", related_name="pos_fiscal_records", required=True,
        on_delete="CASCADE", description="Company",
    )
    issued_at = Datetime(required=True, description="Issued At")
    gross_total = Monetary(default=0.0, description="Gross Total", currency_field="company__currency")

    canonical = Text(
        description="Canonical Payload",
        hint="Exactly what was hashed. Kept so a later audit can re-derive the digest rather "
        "than trust it.",
    )
    previous_digest = Char(max_length=128, description="Previous Digest")
    digest = Char(max_length=128, required=True, description="Digest")
    signature = Text(description="Signature")
    regime = Char(
        max_length=30,
        description="Regime",
        hint="Which fiscal regime minted this record. Stored per record because a company "
        "that changes regime must not reinterpret what it already signed.",
    )

    # ---------------------------------------------------------------- seams

    async def _canonical_payload(cls, document, sequence_number, series):
        """The bytes that get hashed, as a deterministic string.

        Deterministic is the whole requirement: the same sale must produce the same string on
        every machine and every re-derivation, or an audit cannot check the chain. Hence
        sorted keys, fixed decimal places and an ISO timestamp — never a dict's iteration
        order or a locale-formatted number.

        A country module overrides this with the field list and order its authority names.
        """
        await document.fetch_related("company")
        payload = {
            "series": series.code,
            "number": sequence_number,
            "issued_at": _iso(getattr(document, "created_date", None)),
            "company_tax_number": (document.company.tax_number if document.company else "") or "",
            "gross_total": f"{float(getattr(document, 'total', 0) or 0):.2f}",
            "tax_total": f"{float(getattr(document, 'tax_total', 0) or 0):.2f}",
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    async def _digest(cls, canonical, previous_digest):
        """Chain hash: this document's canonical payload, folded onto the previous link.

        SHA-256 in the base. Portugal signs a SHA-1 digest and Spain specifies its own; each
        overrides. What must NOT change per country is that the previous digest participates —
        that is what makes it a chain rather than a pile of independent hashes.
        """
        material = f"{previous_digest or ''}{canonical}".encode("utf-8")
        return hashlib.sha256(material).hexdigest()

    async def _sign(cls, canonical, previous_digest, digest, company_id):
        """A signature over the chain link, or None where the regime requires none.

        Base returns None: an unsigned chain is still tamper-EVIDENT (any edit breaks the
        digests), it is simply not tamper-proof. Countries that require a signature — a
        private key, or an external device — supply it here.

        `company_id` is passed explicitly rather than read from the ambient environment: a
        record is minted for the company that RAISED the document, which is not always the
        company the acting user works in. An offline sale forwarded by someone else would
        otherwise be signed with the wrong company's key, or with none.
        """
        return None

    async def _regime_code(cls, company_id):
        """Which regime is in force for a company. Base: none configured."""
        return await get_model("Configuration").get_config("fiscal_regime", company_id) or "None"

    # ---------------------------------------------------------------- minting

    async def last_for_series(cls, series_id):
        """The most recent link, which the next one chains onto."""
        return await cls.filter(series=series_id).order_by("id DESC").first()

    async def mint(cls, document, document_type="Sale", register_id=None):
        """Append a chain record for `document`, or return None when the company is not
        fiscalized.

        Idempotent per document: a retried finalize (or an offline sale forwarded twice) must
        not consume a second number or append a second link — both would be defects in the
        very property the chain exists to demonstrate.
        """
        # The chain is the system's ledger, never the caller's: a cashier holds no write on
        # it, and must not, yet every sale they finish appends to it. One entry point, so the
        # elevation lives here rather than in each lifecycle hook that mints.
        with elevate():
            company_id = document.company_id
            Series = get_model("FiscalSeries")
            series = await Series.resolve(company_id, document_type, register_id)
            if not series:
                return None  # not fiscalized — the normal state outside the regimes we serve

            model_name = type(document).__name__.replace("fullfinity.", "")
            existing = await cls.filter(document_model=model_name, document_id=document.id).first()
            if existing:
                return existing

            previous = await cls.last_for_series(series.id)
            number = await series.next_number()
            canonical = await cls._canonical_payload(document, number, series)
            digest = await cls._digest(canonical, previous.digest if previous else None)
            signature = await cls._sign(
                canonical, previous.digest if previous else None, digest, company_id
            )

            created = await cls.create(
                series=series.id,
                sequence_number=number,
                document_number=f"{series.code}/{number}",
                document_model=model_name,
                document_id=document.id,
                company=company_id,
                issued_at=getattr(document, "created_date", None) or utc_now(),
                gross_total=float(getattr(document, "total", 0) or 0),
                canonical=canonical,
                previous_digest=previous.digest if previous else None,
                digest=digest,
                signature=signature,
                regime=await cls._regime_code(company_id),
            )
            return created[0]

    async def verify_series(cls, series_id):
        """Re-derive every digest in a series and report the first link that does not match.

        The audit question asked directly. Returns ``{"ok": bool, "checked": int,
        "broken_at": <document_number or None>}`` — a report rather than an exception,
        because the caller is a screen or an export, not a guard.
        """
        records = await cls.filter(series=series_id).order_by("id ASC").all()
        previous = None
        for record in records:
            expected = await cls._digest(record.canonical, previous)
            if expected != record.digest:
                return {"ok": False, "checked": len(records), "broken_at": record.document_number}
            # A Char stores "no previous link" as the empty string, not NULL, so the first
            # record of every chain reads back as `''`. Comparing that to None reported the
            # opening document of every company as tampered — a false alarm on the one record
            # that is always genuine.
            if (record.previous_digest or None) != previous:
                return {"ok": False, "checked": len(records), "broken_at": record.document_number}
            previous = record.digest
        return {"ok": True, "checked": len(records), "broken_at": None}


def _iso(value):
    """A timestamp the digest can depend on. `None` becomes an empty string rather than the
    string "None" — a digest must never encode a Python repr."""
    if not value:
        return ""
    return value.isoformat(timespec="seconds") if hasattr(value, "isoformat") else str(value)
