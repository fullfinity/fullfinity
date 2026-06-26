"""CSAT behaviour re-attached to the free `HelpdeskTicket` via __inherit__.

CSAT is an enterprise add-on, so the rating field, the close-hook, and the rating helpers
live here, not in base helpdesk. The hook runs directly (fail-loud): post-grace, a gated
`HelpdeskRating`/PortalAccess write would raise `LicenseError` and the close fails — acceptable
given the 7-day grace + uninstall path. The `update()` override re-detects the stage close
itself (base `update()` only stamps the core `closed_at`)."""

from fullfinity.engine.base import *
from fullfinity.engine.config import get_config


class HelpdeskTicketCsat(Model):
    __inherit__ = "HelpdeskTicket"

    rating_score = Integer(
        default=0,
        description="Satisfaction",
        calculate="compute_rating_score",
        store=True,
        hint="Most recent CSAT score (0 = not yet rated).",
    )

    @Model.calculate("ratings", "ratings__score")
    async def compute_rating_score(self):
        for record in self:
            if not record.id:
                record.rating_score = 0
                continue
            latest = await get_model("HelpdeskRating").filter(ticket=record).order_by("submitted_at DESC").first()
            record.rating_score = latest.score if latest else 0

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
        base_url = get_config("BASE_URL", "") or ""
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
        await self._send_customer_email(
            subject=f"How did we do? — {self.name}",
            body=(
                "Your support ticket has been resolved. We'd love your feedback — "
                f'please rate your experience here: <a href="{link}">{link}</a>'
            ),
        )
