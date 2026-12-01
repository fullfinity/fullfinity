# SPDX-License-Identifier: Apache-2.0
"""Google OAuth 2.0 helpers — the consent flows, token exchange/refresh, and mailbox lookup —
shared by Gmail (SMTP/IMAP over XOAUTH2) and Google Calendar.

Prefixed with `_` so it is not treated as a model file by discovery — it is a plain helper
module imported relatively by the Google models and routes.
"""

import logging
import urllib.parse
from datetime import datetime, timezone, timedelta

import httpx

from fullfinity.engine.base import *

from ._oauth_state import issue_state, consume_state, safe_return_url

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"

# SMTP and IMAP over XOAUTH2 require Google's restricted full-mail scope — the narrower
# gmail.send / gmail.readonly scopes only authorize the Gmail REST API, not SMTP/IMAP.
# An app in "Internal" mode (Google Workspace) needs no Google verification; an "External"
# app shows the unverified-app screen and is capped at 100 users until Google verifies it.
GMAIL_SCOPE = "https://mail.google.com/"
# Calendar sync and free/busy. A sensitive (not restricted) scope.
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar"

HTTP_TIMEOUT_S = 30.0
# Refresh a little before the token actually expires so an in-flight call never races expiry.
_EXPIRY_SKEW = timedelta(seconds=60)
_MAIL_PURPOSE = "mail"
_CALENDAR_PURPOSE = "calendar"
_MAIL_SERVER_MODELS = ("OutgoingMailServer", "IncomingMailServer")


async def google_integration():
    integ = await get_model("Integration").filter(identifier="integration_google").first()
    if not integ:
        raise UserError(t("The Google integration is not installed."))
    return integ


async def _redirect_uri(path):
    return f"{(await get_param('base_url') or '').rstrip('/')}/{path}"


def build_authorize_url(client_id, redirect_uri, scope, state, code_challenge):
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
        # offline + consent guarantee a refresh_token on every authorization.
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return GOOGLE_AUTH_URL + "?" + urllib.parse.urlencode(params)


def token_error_message(status, body) -> str:
    """A user-facing reason for a rejected token request — interpreted from Google's `error`
    code, never its raw body."""
    error = (body or {}).get("error") if isinstance(body, dict) else None
    if error == "invalid_grant":
        return t("Google no longer accepts this connection (it was revoked, or expired). Connect it again.")
    if error in ("invalid_client", "unauthorized_client"):
        return t("Google rejected the Client ID or Client Secret. Check them on the Google integration.")
    if error == "redirect_uri_mismatch":
        return t("This server's address is not an authorized redirect URI in your Google Cloud credentials.")
    if error:
        return t("Google refused the sign-in ({error}).", error=error)
    return t("Google sign-in failed (HTTP {status}).", status=status)


async def post_token(integ, data) -> dict:
    """POST to Google's token endpoint. Returns the token response; raises UserError with a
    readable reason on rejection or when Google cannot be reached."""
    payload = dict(data, client_id=integ.google_client_id, client_secret=integ.google_client_secret)
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
            resp = await client.post(GOOGLE_TOKEN_URL, data=payload)
    except httpx.HTTPError:
        raise UserError(t("Could not reach Google to sign in. Try again shortly."))
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200 or not body.get("access_token"):
        # The error CODE only — a token response body never belongs in a log line.
        logger.warning("Google token request refused: HTTP %s %s", resp.status_code, body.get("error"))
        raise UserError(token_error_message(resp.status_code, body))
    return body


async def fetch_gmail_address(access_token):
    """The authorized mailbox address, via the Gmail profile endpoint (authorized by the
    full-mail scope, so no extra email/openid scope is needed)."""
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
            resp = await client.get(GMAIL_PROFILE_URL, headers={"Authorization": f"Bearer {access_token}"})
    except httpx.HTTPError:
        return None
    if resp.status_code == 200:
        return resp.json().get("emailAddress")
    return None


async def refresh_google_access_token(server):
    """Return a currently-valid Gmail access token for `server`, refreshing via the stored
    refresh token when the access token is missing or within the skew window of expiry.
    Persists the refreshed token on the record. Returns None when the mailbox isn't
    connected (no refresh token) or the refresh fails."""
    now = datetime.now(timezone.utc)
    expiry = server.oauth_token_expiry
    if expiry is not None and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)

    if server.oauth_access_token and expiry and expiry > now + _EXPIRY_SKEW:
        return server.oauth_access_token

    if not server.oauth_refresh_token:
        return None

    integ = await google_integration()
    try:
        data = await post_token(integ, {"refresh_token": server.oauth_refresh_token, "grant_type": "refresh_token"})
    except UserError as exc:
        logger.error("Gmail token refresh failed for mail server %s: %s", server.id, exc)
        return None
    with elevate():
        await server.update(
            oauth_access_token=data["access_token"],
            oauth_token_expiry=now + timedelta(seconds=int(data.get("expires_in", 3600))),
        )
    return data["access_token"]


async def resolve_calendar_token(user):
    """A valid Calendar access token for `user`, refreshed against the stored expiry (no
    tokeninfo round trip per call). None when the user hasn't connected or the refresh was
    refused — a revoked grant is forgotten, so the profile shows the calendar as disconnected
    instead of failing every sync."""
    # Only the live database: a copy of the database never reaches a user's real calendar. Returning no
    # token is how every caller already reads "not connected" — a meeting saved in a copy is
    # simply not mirrored — and it also stops a copy from rotating the stored refresh token.
    from fullfinity.engine.environment import is_live

    if not await is_live():
        return None
    now = datetime.now(timezone.utc)
    expiry = user.google_token_expiry
    if expiry is not None and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    if user.google_access_token and expiry and expiry > now + _EXPIRY_SKEW:
        return user.google_access_token
    if not user.google_refresh_token:
        return None
    integ = await google_integration()
    try:
        data = await post_token(integ, {"refresh_token": user.google_refresh_token, "grant_type": "refresh_token"})
    except UserError as exc:
        logger.error("Google Calendar token refresh failed for user %s: %s", user.id, exc)
        return None
    vals = {
        "google_access_token": data["access_token"],
        "google_token_expiry": now + timedelta(seconds=int(data.get("expires_in", 3600))),
    }
    if data.get("refresh_token"):
        vals["google_refresh_token"] = data["refresh_token"]
    with elevate():
        await user.update(**vals)
    return data["access_token"]


# --- consent flows --------------------------------------------------------------------


async def start_mail_connect(integ, model_name, record_id, pair_with=None, return_url=None):
    """The consent URL for a mail server (and its opposite-direction pair). Which records the
    tokens land on is held server-side against a single-use state, never in the URL."""
    state, challenge = await issue_state(
        _MAIL_PURPOSE,
        model=model_name,
        record_id=record_id,
        pair_model=pair_with[0] if pair_with else None,
        pair_id=pair_with[1] if pair_with else None,
        return_url=safe_return_url(return_url),
    )
    return build_authorize_url(
        integ.google_client_id, await _redirect_uri("gmail_mail_auth"), GMAIL_SCOPE, state, challenge
    )


async def complete_mail_connect(code, state):
    """The /gmail_mail_auth callback: redeem the state, exchange the code (with its PKCE
    verifier), and store the tokens on the server(s) that started it. Returns where to send
    the browser."""
    saved = await consume_state(_MAIL_PURPOSE, state)
    if saved.get("model") not in _MAIL_SERVER_MODELS or not saved.get("record_id"):
        raise UserError(t("This sign-in link is not for a mail server. Start the connection again."))
    integ = await google_integration()
    tokens = await post_token(integ, {
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": await _redirect_uri("gmail_mail_auth"),
        "code_verifier": saved["verifier"],
    })
    mailbox = await fetch_gmail_address(tokens["access_token"])

    vals = {
        "oauth_access_token": tokens["access_token"],
        "oauth_token_expiry": datetime.now(timezone.utc) + timedelta(seconds=int(tokens.get("expires_in", 3600))),
        "oauth_email": mailbox,
    }
    if tokens.get("refresh_token"):
        vals["oauth_refresh_token"] = tokens["refresh_token"]
    server = await get_model(saved["model"]).filter(id=int(saved["record_id"])).first()
    if not server:
        raise UserError(t("Mail server record not found."))
    with elevate():
        await server.update(**vals)

    # The same grant authorizes SMTP and IMAP, so a mailbox provisioned as a pair gets both
    # directions from this one consent rather than sending the admin round again.
    if saved.get("pair_model") in _MAIL_SERVER_MODELS and saved.get("pair_id"):
        pair = await get_model(saved["pair_model"]).filter(id=int(saved["pair_id"])).first()
        if pair:
            # Name both after the mailbox they turned out to authorize — the placeholder
            # they were created with says nothing once there is more than one.
            with elevate():
                await pair.update(**vals)
                if mailbox:
                    await server.update(name=mailbox)
                    await pair.update(name=mailbox)
    return saved.get("return_url") or "/"


async def start_calendar_connect(integ, return_url=None):
    """The consent URL for the signed-in user's own calendar."""
    state, challenge = await issue_state(_CALENDAR_PURPOSE, return_url=safe_return_url(return_url))
    return build_authorize_url(
        integ.google_client_id, await _redirect_uri("google_auth"), CALENDAR_SCOPE, state, challenge
    )


async def complete_calendar_connect(code, state):
    """The /google_auth callback: redeem the state (it must be this user's own), exchange the
    code, and store the Calendar tokens on THIS user — never on a user named by the browser."""
    saved = await consume_state(_CALENDAR_PURPOSE, state)
    integ = await google_integration()
    tokens = await post_token(integ, {
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": await _redirect_uri("google_auth"),
        "code_verifier": saved["verifier"],
    })
    user = await get_model("User").filter(id=env_ctx.get().user_id).first()
    if not user:
        raise UserError(t("No user record found for the current session."))
    vals = {
        "google_access_token": tokens["access_token"],
        "google_token_expiry": datetime.now(timezone.utc) + timedelta(seconds=int(tokens.get("expires_in", 3600))),
        # A (re)connection starts a fresh change feed: the old cursor belongs to whatever
        # account was connected before.
        "google_calendar_sync_token": None,
    }
    if tokens.get("refresh_token"):
        vals["google_refresh_token"] = tokens["refresh_token"]
    with elevate():
        await user.update(**vals)
    return saved.get("return_url") or "/"
