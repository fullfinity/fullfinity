"""
Portal Access Model (Magic Links)

Provides secure token-based access to portal documents without requiring login.
Tokens can be sent via email and have optional expiration dates.
"""

import secrets
from datetime import datetime, timedelta

from fullfinity.engine.base import *


class PortalAccess(Model):
    """
    Tracks portal access tokens for direct document access (magic links).

    Allows customers to access specific documents without login via secure tokens.
    Tokens can be sent via email and have optional expiration dates.
    """

    _verbose_name = "Portal Access Token"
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
            expires_at = datetime.now() + timedelta(days=expires_days)

        contact_id = contact if isinstance(contact, int) else contact.id

        return await cls.create(
            token=token,
            model=model,
            record_id=record_id,
            contact=contact_id,
            expires_at=expires_at,
        )

    async def validate_token(cls, token: str):
        """
        Validate a token and return the access record if valid.

        Args:
            token: The access token string

        Returns:
            PortalAccess instance if valid, None otherwise
        """
        access = await cls.filter(token=token, is_active=True).prefetch_related("contact").first()

        if not access:
            return None

        # Check expiration
        if access.expires_at and access.expires_at < datetime.now():
            return None

        # Update access stats
        await access.update(
            access_count=(access.access_count or 0) + 1,
            last_accessed=datetime.now(),
        )

        return access

    async def revoke(self):
        """Revoke this access token."""
        await self.update(is_active=False)

    def get_portal_url(self) -> str:
        """Get the full portal URL for this access token."""
        return f"/portal/access/{self.token}"


def clear_portal_cache():
    """Legacy function - no longer needed but kept for compatibility."""
    pass
