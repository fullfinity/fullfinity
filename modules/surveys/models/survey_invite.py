# SPDX-License-Identifier: Apache-2.0
import secrets
from datetime import datetime

from fullfinity.engine.base import *

from ._constants import INVITE_STATES


class SurveyInvite(Model):
    """A per-recipient invitation with an unguessable token.

    Modeled on the platform's ``PortalAccess`` token: the token both *authorizes*
    the response and *identifies* the respondent. Unlike an open link, an invited
    response is deliberately tied to ``contact``/``email``. State advances as the
    recipient opens, starts and completes the survey (feeding invitation analytics
    and the "One per invitation" limit).
    """

    _verbose_name = "Survey Invitation"
    _name_field = "email"
    _order_by = ["created_date DESC"]
    # Nothing locks: the status is the invitation's delivery funnel (sent, opened, started,
    # completed), advanced by the system as the recipient acts; expiry and deactivation stay
    # the sender's to adjust at any point.
    _controlled_edits = []

    survey = ManyToOne(
        "Survey", related_name="invites", required=True,
        on_delete="CASCADE", index=True, description="Survey",
    )
    contact = ManyToOne(
        "Contact", related_name="survey_invites", on_delete="SET NULL",
        description="Contact",
    )
    email = Char(max_length=255, description="Email")
    token = Char(max_length=64, index=True, description="Token")
    state = Selection(choices=INVITE_STATES, default="Draft", required=True, description="Status")
    sent_at = Datetime(description="Sent At")
    expires_at = Datetime(description="Expires At", hint="Leave empty for no expiration.")
    active = Boolean(default=True, description="Active")
    tracking_identifier = Char(max_length=64, index=True, description="Tracking Id")

    responses = OneToMany(related_model="SurveyResponse", related_name="invite", description="Responses")

    async def create(cls, records):
        for record in records:
            if not record.get("token"):
                record["token"] = secrets.token_urlsafe(32)
        return await super().create(records)

    async def validate_token(cls, token: str):
        """Return the invite for a valid, active, unexpired token, else None.

        Mirrors ``PortalAccess.validate_token`` — a plaintext exact-match lookup
        on a high-entropy token (the house pattern), gated on ``active`` and
        expiry. The `active=True` is written out rather than left to the archived
        filter so the token check reads as a token check, not as a default."""
        invite = await cls.filter(token=token, active=True).prefetch_related("survey", "contact").first()
        if not invite:
            return None
        if invite.expires_at and invite.expires_at < utc_now():
            return None
        return invite

    async def mark_opened(self):
        for invite in self:
            if invite.state in ("Draft", "Sent"):
                await invite.update(state="Opened")

    async def mark_started(self):
        for invite in self:
            if invite.state in ("Draft", "Sent", "Opened"):
                await invite.update(state="Started")

    async def mark_completed(self, response=None):
        for invite in self:
            await invite.update(state="Completed")

    def get_survey_url(self):
        return f"/survey/{self.token}"
