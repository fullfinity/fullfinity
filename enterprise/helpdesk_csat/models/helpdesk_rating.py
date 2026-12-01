# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import datetime

from fullfinity.engine.base import *


class HelpdeskRating(Model):
    """A customer-satisfaction (CSAT) rating left on a ticket — typically captured
    via the portal / a magic-link page after the ticket is resolved."""

    _verbose_name = "Helpdesk Rating"
    _name_field = "ticket"
    _order_by = ["submitted_at DESC"]

    ticket = ManyToOne(
        "HelpdeskTicket",
        related_name="ratings",
        required=True,
        index=True,
        on_delete="CASCADE",
    )
    contact = ManyToOne(
        "Contact",
        related_name="helpdesk_ratings",
        description="Customer",
        on_delete="SET NULL",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
    )
    score = Integer(required=True, description="Score", hint="1 (worst) to 5 (best).")
    comment = Text(description="Comment")
    submitted_at = Datetime(default=lambda self: utc_now(), description="Submitted At")

    @Model.validate("score")
    async def validate_score(self):
        if self.score is None or self.score < 1 or self.score > 5:
            raise UserError("Rating score must be between 1 and 5.")
