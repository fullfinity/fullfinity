# SPDX-License-Identifier: Apache-2.0
"""Microsoft 365 (Microsoft identity platform v2.0) OAuth helpers for SMTP/IMAP XOAUTH2.

Prefixed with `_` so discovery does not treat it as a model file — it is a plain helper
module imported relatively by the Microsoft 365 models and route.

Mail authenticates SMTP AUTH and IMAP with OAuth (XOAUTH2), never a password: Exchange Online
is retiring Basic authentication for SMTP AUTH client submission (off by default for existing
tenants from the end of December 2026), and OAuth is the supported path. SMTP AUTH itself must
still be allowed for the mailbox in the tenant (it is off by default in newer tenants).
"""

import base64
import json
import logging
import urllib.parse
from datetime import datetime, timezone, timedelta

# outbound: OAuth sign-in and token refresh only; every caller that sends, fetches or syncs is guarded first (Message delivery, mail fetch, the calendar token resolver).
import httpx

from fullfinity.engine.base import *

from ._oauth_state import issue_state, consume_state, safe_return_url

logger = logging.getLogger(__name__)

# Identity platform v2.0 endpoints are tenant-scoped; {tenant} is the app's Directory ID or "common".
AUTH_URL_TMPL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize"
TOKEN_URL_TMPL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"

# SMTP/IMAP XOAUTH2 use Outlook resource scopes. offline_access yields a refresh token;
# openid/email/profile let us read the mailbox address from the returned id_token. All
# requested scopes share the Outlook + OIDC audience (Graph scopes are NOT mixed in — a
# v2 access token is issued for a single resource).
MS_SCOPES = (
    "https://outlook.office365.com/SMTP.Send "
    "https://outlook.office365.com/IMAP.AccessAsUser.All "
    "offline_access openid email profile"
)

HTTP_TIMEOUT_S = 30.0
_EXPIRY_SKEW = timedelta(seconds=60)
_MAIL_PURPOSE = "mail"


async def microsoft_integration():
    integ = await get_model("Integration").filter(identifier="integration_microsoft365").first()
    if not integ:
        raise UserError(t("The Microsoft 365 integration is not installed."))
    return integ


def _tenant(integ):
    return integ.microsoft_tenant or "common"


def build_authorize_url(integ, redirect_uri, scopes, state, code_challenge):
    params = {
        "client_id": integ.microsoft_client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": scopes,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "prompt": "consent",
    }
    return AUTH_URL_TMPL.format(tenant=_tenant(integ)) + "?" + urllib.parse.urlencode(params)


def token_error_message(status, body) -> str:
    """A user-facing reason for a rejected token request. Microsoft's `error_description`
    carries trace and correlation ids and AADSTS internals, so only the `error` code is
    interpreted — never echoed raw."""
    error = (body or {}).get("error") if isinstance(body, dict) else None
    if error == "invalid_grant":
        return t("Microsoft 365 no longer accepts this connection. Connect it again.")
    if error in ("invalid_client", "unauthorized_client"):
        return t("Microsoft 365 rejected the Client ID or Client Secret. Check them on the Microsoft 365 integration (secrets expire).")
    if error:
        return t("Microsoft 365 refused the sign-in ({error}).", error=error)
    return t("Microsoft 365 sign-in failed (HTTP {status}).", status=status)


async def post_token(integ, data) -> dict:
    """POST to the tenant's token endpoint. Returns the token response; raises UserError with
    a readable reason on rejection or when Microsoft cannot be reached."""
    payload = dict(data, client_id=integ.microsoft_client_id, client_secret=integ.microsoft_client_secret)
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
            resp = await client.post(TOKEN_URL_TMPL.format(tenant=_tenant(integ)), data=payload)
    except httpx.HTTPError:
        raise UserError(t("Could not reach Microsoft 365 to sign in. Try again shortly."))
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200 or not body.get("access_token"):
        # Logged by error CODE only — the body can carry tokens on success and correlation
        # ids on failure; neither belongs in a log line.
        logger.warning("Microsoft 365 token request refused: HTTP %s %s", resp.status_code, body.get("error"))
        raise UserError(token_error_message(resp.status_code, body))
    return body


def mailbox_from_id_token(id_token):
    """Read the mailbox address from the OIDC id_token without verifying the signature
    (we only need the address for display; the tokens themselves are what authenticate,
    and the id_token arrived straight from the token endpoint over TLS)."""
    if not id_token:
        return None
    try:
        payload_b64 = id_token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)  # restore base64 padding
        claims = json.loads(base64.urlsafe_b64decode(payload_b64))
        return claims.get("preferred_username") or claims.get("email")
    except Exception:
        return None


async def refresh_microsoft_access_token(server):
    """Return a currently-valid Microsoft 365 access token for `server`, refreshing via the
    stored refresh token when needed and persisting the result. None when not connected or
    the refresh fails. Microsoft rotates the refresh token, so the new one is stored too."""
    now = datetime.now(timezone.utc)
    expiry = server.oauth_token_expiry
    if expiry is not None and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)

    if server.oauth_access_token and expiry and expiry > now + _EXPIRY_SKEW:
        return server.oauth_access_token

    if not server.oauth_refresh_token:
        return None

    integ = await microsoft_integration()
    try:
        data = await post_token(integ, {
            "refresh_token": server.oauth_refresh_token,
            "grant_type": "refresh_token",
            "scope": MS_SCOPES,
        })
    except UserError as exc:
        logger.error("Microsoft 365 token refresh failed for mail server %s: %s", server.id, exc)
        return None

    vals = {
        "oauth_access_token": data["access_token"],
        "oauth_token_expiry": now + timedelta(seconds=int(data.get("expires_in", 3600))),
    }
    # Microsoft rotates refresh tokens on use — keep the latest.
    if data.get("refresh_token"):
        vals["oauth_refresh_token"] = data["refresh_token"]
    with elevate():
        await server.update(**vals)
    return data["access_token"]


_MAIL_SERVER_MODELS = ("OutgoingMailServer", "IncomingMailServer")


async def mail_redirect_uri():
    return f"{(await get_param('base_url') or '').rstrip('/')}/microsoft_mail_auth"


async def start_mail_connect(integ, model_name, record_id, pair_with=None, return_url=None):
    """The consent URL for a mail server (and its opposite-direction pair). The record ids
    travel in the server-side state, not the URL."""
    state, challenge = await issue_state(
        _MAIL_PURPOSE,
        model=model_name,
        record_id=record_id,
        pair_model=pair_with[0] if pair_with else None,
        pair_id=pair_with[1] if pair_with else None,
        return_url=safe_return_url(return_url),
    )
    return build_authorize_url(integ, await mail_redirect_uri(), MS_SCOPES, state, challenge)


async def complete_mail_connect(code, state):
    """The /microsoft_mail_auth callback: redeem the state, exchange the code (with its PKCE
    verifier) and store the tokens on the server(s) that started it. Returns where to send
    the browser."""
    saved = await consume_state(_MAIL_PURPOSE, state)
    if saved.get("model") not in _MAIL_SERVER_MODELS or not saved.get("record_id"):
        raise UserError(t("This sign-in link is not for a mail server. Start the connection again."))
    integ = await microsoft_integration()
    tokens = await post_token(integ, {
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": await mail_redirect_uri(),
        "scope": MS_SCOPES,
        "code_verifier": saved["verifier"],
    })
    await store_mailbox_tokens(
        saved["model"], saved["record_id"], tokens, saved.get("pair_model"), saved.get("pair_id")
    )
    return saved.get("return_url") or "/"


async def store_mailbox_tokens(model_name, record_id, tokens, pair_model=None, pair_id=None):
    """Write a consent's tokens onto the mail-server record that started it — and onto the
    opposite-direction server provisioned with it, since the same grant authorizes SMTP and
    IMAP. A pair is renamed after the mailbox it turned out to authorize: the placeholder it
    was created with says nothing once there is more than one."""
    server = await get_model(model_name).filter(id=int(record_id)).first()
    if not server:
        raise UserError(t("Mail server record not found."))
    mailbox = mailbox_from_id_token(tokens.get("id_token"))
    vals = {
        "oauth_access_token": tokens.get("access_token"),
        "oauth_token_expiry": datetime.now(timezone.utc) + timedelta(seconds=int(tokens.get("expires_in", 3600))),
        "oauth_email": mailbox,
    }
    if tokens.get("refresh_token"):
        vals["oauth_refresh_token"] = tokens["refresh_token"]
    with elevate():
        await server.update(**vals)

    if pair_model in _MAIL_SERVER_MODELS and pair_id:
        pair = await get_model(pair_model).filter(id=int(pair_id)).first()
        if pair:
            with elevate():
                await pair.update(**vals)
                if mailbox:
                    await server.update(name=mailbox)
                    await pair.update(name=mailbox)
    return server
