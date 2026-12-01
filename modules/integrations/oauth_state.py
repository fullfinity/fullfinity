# SPDX-License-Identifier: Apache-2.0
"""OAuth `state` for an integration's consent flow — an opaque, single-use, user-bound token.

One implementation for every provider whose connect is an OAuth redirect (Google and
Microsoft 365 today). It was written twice, identically, once per module — two answers to
one security question, free to drift. Each provider passes its own `owner` (its module
identifier), which namespaces the stored state, so a state issued for one provider can never
be redeemed by another's callback even when both use the same purpose name.

The state used to BE the payload (`model=…&record_id=…&return_url=…`, or `user_id=…`), sent
to the browser in clear and trusted on the way back. Anyone signed in could craft one: point
`user_id` at a colleague and the tokens of the attacker's own account were stored
on the colleague, whose meetings then synced into the attacker's calendar; point it at a mail
server and the company's outgoing mail ran through the attacker's mailbox; and `return_url`
was an open redirect. Now the browser carries only a random handle. What it stands for is
kept server-side, it expires, it can be redeemed once, and only by the user who started it —
and PKCE (S256) binds the authorization code to this same server-side record.
"""

import base64
import hashlib
import secrets
from urllib.parse import urlsplit, urlunsplit

from fullfinity.engine.base import *

_TTL_S = 600


async def issue_state(owner: str, purpose: str, **payload):
    """Start a consent: returns (state, code_challenge). `payload` is what the callback needs
    (which record to write to, where to return) and never leaves the server."""
    env = env_ctx.get()
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    record = dict(payload, purpose=purpose, user_id=env.user_id, verifier=verifier)
    await env.valstore(owner).set(f"oauth_state:{state}", record, ttl=_TTL_S)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return state, challenge


async def consume_state(owner: str, purpose: str, state: str) -> dict:
    """Redeem a state exactly once, for the user who issued it. Raises UserError otherwise —
    an unknown, expired, replayed, other-purpose or other-user state never reaches the token
    exchange."""
    env = env_ctx.get()
    store = env.valstore(owner)
    key = f"oauth_state:{state}" if state else None
    saved = await store.get(key) if key else None
    # `delete` reports how many keys it removed: of two racing callbacks exactly one gets 1.
    if not saved or await store.delete(key) != 1:
        raise UserError(t("This sign-in link has expired or was already used. Start the connection again."))
    if saved.get("purpose") != purpose or saved.get("user_id") != env.user_id:
        raise UserError(t("This sign-in link was started by someone else. Start the connection again."))
    return saved


def safe_return_url(url) -> str:
    """Where to send the browser after consent: a path on THIS site, never another host.
    The page a flow starts from arrives as a full URL; only its path, query and fragment are
    kept, so whatever host it named, the redirect stays here."""
    parts = urlsplit(url or "")
    path = urlunsplit(("", "", parts.path, parts.query, parts.fragment))
    if not path.startswith("/") or path.startswith("//") or path.startswith("/\\"):
        return "/"
    return path
