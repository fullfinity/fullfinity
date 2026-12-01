# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""CSAT behaviour re-attached to the free `HelpdeskTicket` via __inherit__.

CSAT is an enterprise add-on, so the rating field, the close-hook, and the rating helpers
live here, not in base helpdesk. The hook runs directly and is never guarded by a licence check
of its own: an install past its grace refuses the agent closing the ticket long before this runs,
and one whose licence is fine reaches the `HelpdeskRating` write normally. The `update()`
override re-detects the stage close itself (base `update()` only stamps the core `closed_at`)."""

from fullfinity.engine.base import *


class HelpdeskTicketCsat(Model):
    __inherit__ = "HelpdeskTicket"

    rating_score = Integer(
        default=0,
        description="Satisfaction",
        calculate="compute_rating_score",
        store=True,
        hint="Most recent CSAT score (0 = not yet rated).",
    )

    rating_count = Integer(
        default=0,
        description="Ratings",
        aggregate=Count("ratings"),
        store=False,
        hint="How many times this ticket has been rated.",
    )

    async def action_view_ratings(self):
        """Drill from the smart button to this ticket's ratings."""
        return await get_action(
            identifier="helpdesk_rating_action", global_filter=f"Q(ticket={self.id})"
        )

    @Model.calculate("ratings", "ratings__score")
    async def compute_rating_score(self):
        """The most recent rating's score per ticket — ONE query for the page.

        Not a `Max()` aggregate: this is the score of the LATEST rating, not the highest one
        ever given. Read newest-first and keep the first seen per ticket.
        """
        records = [record for record in self]
        for record in records:
            record.rating_score = 0
        ids = [record.id for record in records if record.id]
        if not ids:
            return

        latest = {}
        for row in (
            await get_model("HelpdeskRating")
            .filter(ticket__in=ids)
            .order_by("submitted_at DESC")
            .all()
        ):
            latest.setdefault(row.ticket_id, row.score)
        for record in records:
            record.rating_score = latest.get(record.id, 0)

    async def update(cls, records, **vals):
        # Re-detect the close transition (base update() only stamps closed_at).
        is_close = None
        if "stage" in vals:
            new_stage = vals["stage"]
            if new_stage is not None and not isinstance(new_stage, Model):
                new_stage = await get_model("HelpdeskStage").filter(id=new_stage).first()
            if new_stage is not None:
                is_close = bool(new_stage.is_close)

        result = await super().update(records, **vals)

        if is_close:
            for ticket in records:
                await ticket._maybe_request_rating()
        return result

    async def submit_rating(self, score, comment=None, contact=None):
        """Record a CSAT rating from the customer (typically via the portal page)."""
        if contact is None:
            await self.fetch_related("contact")
            contact = self.contact
        return (
            await get_model("HelpdeskRating").create(
                ticket=self, contact=contact, score=score, comment=comment
            )
        )[0]

    async def _rating_link(self):
        """Issue a magic-link to the public CSAT page — no login required, the way a
        customer rates support straight from the closing email."""
        await self.fetch_related("contact")
        if not self.contact:
            return None
        access = await get_model("PortalAccess").generate_token(
            model="HelpdeskTicket", record_id=self.id, contact=self.contact, expires_days=30
        )
        base_url = await get_base_url()
        return f"{base_url}/support/rate/{access.token}"

    async def _maybe_request_rating(self):
        """On close, invite the customer to rate their support (if enabled and we have a
        way to reach them). A second close after a reopen sends a fresh request."""
        CompanyConfig = get_model("CompanyConfig")
        enabled = await CompanyConfig.get_value("helpdesk_rating_on_close", self.company_id, default=True)
        if not enabled:
            return
        link = await self._rating_link()
        if not link:
            return
        # Templates through t(), not f-strings: a composed sentence can never match a
        # catalogue entry, so the invitation went out in English to every customer.
        await self._send_customer_email(
            subject=t("How did we do? — {subject}", subject=self.name),
            body=t(
                "Your support ticket has been resolved. We'd love your feedback — please rate "
                "your experience here: {link}",
                link=f'<a href="{link}">{link}</a>',
            ),
        )
