# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import datetime, timezone

from fullfinity.engine.base import *


class SignatureLog(Model):
    """Append-only audit event on a request. Every meaningful action — sent,
    viewed, signed, declined, completed, reminded — writes one row. This stream
    is the source of truth for the completion certificate; nothing edits or
    deletes a log row after it is written."""

    _verbose_name = "Signature Event"
    _name_field = "event"
    _order_by = ["id ASC"]

    request = ManyToOne(
        "SignatureRequest",
        related_name="logs",
        required=True,
        description="Request",
        on_delete="CASCADE",
    )
    # Follows its document, so company isolation and cross-company write checks apply:
    # without it, signer names, emails and IPs, roles and placed fields of every company's
    # documents were readable to a user whose selection was one company.
    company = ManyToOne(
        "Company",
        related_name="signature_logs_company",
        description="Company",
        related_field="request__company",
        # STORED: read isolation keys on a company column, and skips a non-stored one.
        store=True,
        on_delete="SET NULL",
    )
    event = Selection(
        choices=["Created", "Sent", "Viewed", "Signed", "Completed", "Declined", "Reminded", "Expired"],
        required=True,
        description="Event",
    )
    signer = ManyToOne(
        "SignatureSigner",
        related_name="logs",
        description="Signer",
        on_delete="SET NULL",
    )
    actor = Char(max_length=255, description="Actor")
    ip = Char(max_length=64, description="IP Address")
    detail = Char(max_length=255, description="Detail")
    timestamp = Datetime(default=lambda self: datetime.now(timezone.utc), description="When")
