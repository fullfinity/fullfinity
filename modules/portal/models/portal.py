# SPDX-License-Identifier: Apache-2.0
"""
Portal Access Model (Magic Links)

Provides secure token-based access to portal documents without requiring login.
Tokens can be sent via email and have optional expiration dates.
"""

import hmac
import secrets
from datetime import datetime, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.filter_utils import get_field_value


class PortalAccess(Model):
    """
    Tracks portal access tokens for direct document access (magic links).

    Allows customers to access specific documents without login via secure tokens.
    Tokens can be sent via email and have optional expiration dates.
    """

    _verbose_name = "Portal Access Token"
    _name_field = "contact"
    _order_by = ["created_date DESC"]

    token = Char(
        max_length=64,
        required=True,
        index=True,
        description="Access Token",
    )
    model = Char(
        max_length=255,
        required=True,
        description="Document Model",
    )
    record_id = Integer(
        nullable=True,
        required=True,
        description="Document ID",
    )
    contact = ManyToOne(
        "Contact",
        related_name="portal_access_tokens",
        required=True,
        on_delete="CASCADE",
        description="Contact",
    )
    expires_at = Datetime(
        description="Expiration Date",
        hint="Leave empty for no expiration",
    )
    access_count = Integer(
        default=0,
        description="Access Count",
    )
    last_accessed = Datetime(
        description="Last Accessed",
    )
    is_active = Boolean(
        default=True,
        description="Active",
    )

    async def generate_token(cls, model: str, record_id: int, contact, expires_days: int | None = 30):
        """
        Generate a new access token for a document.

        Args:
            model: The model name (e.g., "SaleOrder")
            record_id: The document ID
            contact: The Contact instance or ID
            expires_days: Days until expiration (None for no expiration)

        Returns:
            PortalAccess instance with the generated token
        """
        token = secrets.token_urlsafe(48)
        expires_at = None
        if expires_days is not None:
            expires_at = utc_now() + timedelta(days=expires_days)

        contact_id = contact if isinstance(contact, int) else contact.id

        return await cls.create(
            token=token,
            model=model,
            record_id=record_id,
            contact=contact_id,
            expires_at=expires_at,
        )

    async def get_or_create_token(cls, model: str, record_id: int, contact, expires_days: int = 90):
        """The document's access token for this contact — reused if one is already live.

        Minting per send would give the same document a new URL in every email about it, so
        an older mail's link would keep working while pointing at a different token row, and
        a resent invoice would leave a trail of tokens nobody can revoke in one action. One
        token per (document, contact) instead: a resend hands back the same URL and pushes
        its expiry out, so the link in the customer's oldest email stays the live one.

        An expired or revoked token is never revived — that would undo a deliberate revoke.
        A fresh one is minted alongside it, and the dead row stays as the audit trail.
        """
        contact_id = contact if isinstance(contact, int) else contact.id

        existing = await cls.filter(
            model=model, record_id=record_id, contact=contact_id, is_active=True
        ).order_by("created_date DESC").first()

        if existing:
            expired = existing.expires_at and existing.expires_at < utc_now()
            if not expired:
                if expires_days is not None:
                    await existing.update(expires_at=utc_now() + timedelta(days=expires_days))
                return existing

        return await cls.generate_token(model, record_id, contact_id, expires_days=expires_days)

    async def validate_token(cls, token: str):
        """
        Validate a token and return the access record if valid.

        Args:
            token: The access token string

        Returns:
            PortalAccess instance if valid, None otherwise
        """
        if not token:
            return None
        access = await cls.filter(token=token, is_active=True).prefetch_related("contact").first()

        # Constant-time confirmation of the secret on top of the indexed lookup.
        if not access or not hmac.compare_digest(access.token or "", token):
            return None

        # Check expiration
        if access.expires_at and access.expires_at < utc_now():
            return None

        # Update access stats
        await access.update(
            access_count=access.access_count + 1,
            last_accessed=utc_now(),
        )

        return access

    async def revoke(self):
        """Revoke this access token."""
        await self.update(is_active=False)

    def get_portal_url(self) -> str:
        """Get the full portal URL for this access token."""
        return f"/portal/access/{self.token}"

    async def document_url(cls, model: str, record_id: int, expires_days: int = 90):
        """The absolute magic-link URL for a document, or None when there isn't one.

        None is the ordinary answer, not a failure: plenty of models are never published to
        the portal, and a document with nobody to bind a token to has no customer-facing
        URL. Every caller must handle it.

        One implementation for every surface that hands a customer a link — the "View
        Online" button on outbound mail, and the QR printed on a document. Minting the same
        URL two ways would mean an emailed link and a printed one pointing at different
        tokens for the same document, so revoking one would leave the other live.
        """
        base_url = await get_base_url()
        if not base_url:
            return None  # a relative link is useless in an inbox or on paper

        # Callers run as whoever is sending or printing — the mail cron's scheduler user, or
        # a salesperson without rights over PortalAccess. Elevate for the same reason the
        # portal routes do: this is framework config plus the one record we are already
        # putting in front of this very contact, so the token grants them nothing new.
        with elevate():
            action = (
                await get_model("PortalAction")
                .filter(model__name=model, active=True)
                .order_by("sequence ASC")
                .first()
            )
            if not action:
                return None  # model isn't published to the portal

            record = await get_model(model).filter(id=record_id).first()
            if not record:
                return None  # deleted between queueing and sending

            # The field naming the customer is configuration (`PortalAction.contact_field`),
            # because each document type spells it differently — so the lookup is genuinely
            # dynamic and goes through the engine's path accessor rather than a hardcoded
            # name. The portal routes read the same field to scope a customer's documents.
            contact = await get_field_value(record, action.contact_field or "contact")
            if not contact:
                return None  # nobody to bind the token to

            access = await cls.get_or_create_token(
                model, record_id, contact, expires_days=expires_days
            )

        return f"{base_url}{access.get_portal_url()}"


def clear_portal_cache():
    """Legacy function - no longer needed but kept for compatibility."""
    pass
