# SPDX-License-Identifier: Apache-2.0
"""Stateless signed tokens for the public consent surface (unsubscribe / preferences /
double-opt-in confirm).

An unsubscribe link must work with no session and no per-recipient DB row to look up — the
mail client (Gmail/Apple) may fire it from the ``List-Unsubscribe-Post`` header without the
user ever visiting. So the token is a self-contained HMAC signature over
``(purpose, contact_id, list_id)`` using ``SECRET_KEY`` narrowed to this database (the same
key the attachment/file URLs use). No state, no expiry table — revocation is the
suppression list itself.
"""

import base64
import hashlib
import hmac

from fullfinity.engine.utils import database_signing_key


def _secret() -> bytes:
    # Required, never defaulted: with a published fallback anyone could mint a token for any
    # contact and unsubscribe, subscribe or confirm them at will. And bound to this database:
    # contact ids repeat across the databases one server hosts, so a key shared by all of them
    # let one tenant's link act on another tenant's contact with the same id.
    return database_signing_key()


def _sign(payload: str) -> str:
    sig = hmac.new(_secret(), payload.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(sig).decode().rstrip("=")


def make_token(purpose: str, contact_id: int, list_id: int = 0, campaign_id: int = 0) -> str:
    """Build a signed token for a consent action. ``list_id`` is 0 for a global action
    (unsubscribe from everything / open the preference centre). ``campaign_id`` names the
    campaign whose email carried the link, so an unsubscribe is counted against it; a token
    without one signs exactly what it always did, so links already in inboxes keep working."""
    body = f"{purpose}:{int(contact_id)}:{int(list_id or 0)}"
    if campaign_id:
        body += f":{int(campaign_id)}"
    b64 = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    return f"{b64}.{_sign(body)}"


def _read(purpose: str, token: str):
    """The verified integers of a token — ``[contact_id, list_id]`` or
    ``[contact_id, list_id, campaign_id]`` — or None."""
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    try:
        pad = "=" * (-len(b64) % 4)
        body = base64.urlsafe_b64decode(b64 + pad).decode()
    except Exception:
        return None
    if not hmac.compare_digest(sig, _sign(body)):
        return None
    parts = body.split(":")
    if len(parts) not in (3, 4) or parts[0] != purpose:
        return None
    try:
        return [int(p) for p in parts[1:]]
    except ValueError:
        return None


def read_token(purpose: str, token: str):
    """Verify a token and return ``(contact_id, list_id)`` if the signature is valid and the
    purpose matches, else ``None``. Constant-time signature comparison."""
    values = _read(purpose, token)
    return (values[0], values[1]) if values else None


def token_campaign(purpose: str, token: str) -> int:
    """The campaign a verified token names, or 0 (none, or not a valid token)."""
    values = _read(purpose, token)
    return values[2] if values and len(values) == 3 else 0
