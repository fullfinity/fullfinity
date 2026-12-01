# SPDX-License-Identifier: Apache-2.0
"""Zoom OAuth and REST helpers — the per-user consent flow, token exchange/refresh, and the
Meetings API calls a video link needs.

Built against Zoom's General app (user-managed) OAuth: https://developers.zoom.us/docs/integrations/oauth/
and the Meetings API: https://developers.zoom.us/docs/api/meetings/

Prefixed with `_` so model discovery skips it; the Zoom models and routes import it relatively.
"""

import asyncio
import base64
import logging
import urllib.parse
from datetime import datetime, timedelta, timezone

import httpx

from fullfinity.engine.base import *

from ._oauth_state import consume_state, issue_state, safe_return_url

logger = logging.getLogger(__name__)

ZOOM_AUTH_URL = "https://zoom.us/oauth/authorize"
ZOOM_TOKEN_URL = "https://zoom.us/oauth/token"
ZOOM_REVOKE_URL = "https://zoom.us/oauth/revoke"
ZOOM_API = "https://api.zoom.us/v2"

IDENTIFIER = "integration_zoom"
HTTP_TIMEOUT_S = 30.0
# Refresh a little before the token expires, so a call in flight never races the expiry.
_EXPIRY_SKEW = timedelta(seconds=60)
_MAX_ATTEMPTS = 3
_MAX_RETRY_WAIT_S = 10.0
_CONNECT_PURPOSE = "connect"
_CALLBACK_PATH = "zoom_auth"
# Zoom's own error code for "Meeting does not exist" (with HTTP 404).
MEETING_NOT_FOUND = 3001


def zoom_configured(integration):
    """True when this deployment has a Zoom app registered: a client id and secret are what
    a user authorizes against, so without them there is nothing to connect."""
    return bool(integration and integration.zoom_client_id and integration.zoom_client_secret)


async def active_zoom_integration():
    """The Zoom integration when it is set up, else None. Elevated: whether a provider is
    configured is system plumbing, not something an ordinary user may read."""
    with elevate():
        integration = await get_model("Integration").filter(identifier=IDENTIFIER).first()
    return integration if zoom_configured(integration) else None


def _basic_auth(integration):
    pair = f"{integration.zoom_client_id}:{integration.zoom_client_secret}".encode()
    return "Basic " + base64.b64encode(pair).decode()


async def _redirect_uri():
    return f"{(await get_param('base_url') or '').rstrip('/')}/{_CALLBACK_PATH}"


def token_error_message(status, body) -> str:
    """A user-facing reason for a refused token request — read from Zoom's `error` code (or
    `reason`), never its raw body."""
    error = (body or {}).get("error") if isinstance(body, dict) else None
    if error == "invalid_grant":
        return t("Zoom no longer accepts this connection (it was revoked, or expired). Connect Zoom again.")
    if error in ("invalid_client", "unauthorized_client"):
        return t("Zoom rejected the Client ID or Client Secret. Check them on the Zoom integration.")
    if error == "invalid_request" and "redirect" in str((body or {}).get("reason", "")).lower():
        return t("This server's address is not an allowed redirect URL in your Zoom app.")
    if error:
        return t("Zoom refused the sign-in ({error}).", error=error)
    return t("Zoom sign-in failed (HTTP {status}).", status=status)


async def post_token(integration, data) -> dict:
    """POST to Zoom's token endpoint, the client authenticated with HTTP Basic as Zoom asks.
    Returns the token response; raises UserError with a readable reason otherwise."""
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                ZOOM_TOKEN_URL, data=data, headers={"Authorization": _basic_auth(integration)},
            )
    except httpx.HTTPError:
        raise UserError(t("Could not reach Zoom to sign in. Try again shortly."))
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200 or not body.get("access_token"):
        # The error CODE only — a token response body never belongs in a log line.
        logger.warning("Zoom token request refused: HTTP %s %s", resp.status_code, body.get("error"))
        raise UserError(token_error_message(resp.status_code, body))
    return body


def _token_vals(tokens):
    vals = {
        "zoom_access_token": tokens["access_token"],
        "zoom_token_expiry": datetime.now(timezone.utc) + timedelta(seconds=int(tokens.get("expires_in", 3600))),
    }
    # Zoom returns a new refresh token with every refresh and asks that the latest always be
    # used, so it is stored every time one comes back.
    if tokens.get("refresh_token"):
        vals["zoom_refresh_token"] = tokens["refresh_token"]
    return vals


async def resolve_zoom_token(user):
    """A valid Zoom access token for `user`, refreshed when it is about to expire. None when
    they have not connected, or the refresh was refused (a revoked or 90-day-expired grant is
    forgotten, so My Profile shows Zoom as disconnected rather than failing every save)."""
    # Only the live database: a copy must never create real meetings in someone's Zoom
    # account, nor rotate the refresh token the live database depends on.
    from fullfinity.engine.environment import is_live

    if not user or not await is_live():
        return None
    now = datetime.now(timezone.utc)
    expiry = user.zoom_token_expiry
    if expiry is not None and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    if user.zoom_access_token and expiry and expiry > now + _EXPIRY_SKEW:
        return user.zoom_access_token
    if not user.zoom_refresh_token:
        return None
    integration = await active_zoom_integration()
    if not integration:
        return None
    try:
        tokens = await post_token(integration, {
            "grant_type": "refresh_token", "refresh_token": user.zoom_refresh_token,
        })
    except UserError as exc:
        logger.error("Zoom token refresh failed for user %s: %s", user.id, exc)
        with elevate():
            await user.update(zoom_access_token=None, zoom_refresh_token=None, zoom_token_expiry=None)
        return None
    with elevate():
        await user.update(**_token_vals(tokens))
    return tokens["access_token"]


async def zoom_api(method, path, access_token, *, json_body=None, params=None):
    """One Zoom REST call. Rate limiting (429) is retried with backoff, honouring Retry-After.
    Returns (status, json_or_None); status 0 when Zoom could not be reached."""
    url = path if path.startswith("http") else f"{ZOOM_API}{path}"
    headers = {"Authorization": f"Bearer {access_token}"}
    resp = None
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
        for attempt in range(_MAX_ATTEMPTS):
            try:
                resp = await client.request(method, url, headers=headers, json=json_body, params=params)
            except httpx.HTTPError as exc:
                logger.warning("Zoom %s %s failed: %s", method, path.split("?")[0], type(exc).__name__)
                return 0, None
            if resp.status_code == 429 and attempt < _MAX_ATTEMPTS - 1:
                try:
                    wait = float(resp.headers.get("Retry-After") or 0)
                except ValueError:
                    wait = 0
                await asyncio.sleep(min(_MAX_RETRY_WAIT_S, wait or 2 ** attempt))
                continue
            break
    if resp.status_code == 204 or not resp.content:
        return resp.status_code, None
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, None


def api_error_message(status, data) -> str:
    """A short, user-facing reason for a failed Zoom call — Zoom's own `message`, trimmed."""
    if status == 0:
        return t("Zoom could not be reached.")
    if status == 401:
        return t("Zoom no longer accepts this connection. Connect Zoom again under My Profile.")
    if status == 429:
        return t("Zoom is limiting requests for this account (a user may create or change at most 100 meetings a day). Try again later.")
    message = (data or {}).get("message") if isinstance(data, dict) else None
    if message:
        return str(message)[:200]
    return t("Zoom answered HTTP {status}.", status=status)


def is_meeting_gone(status, data) -> bool:
    """Whether Zoom says the meeting no longer exists — deleted in Zoom itself."""
    return status == 404 and (not isinstance(data, dict) or data.get("code") in (None, MEETING_NOT_FOUND))


# --- consent flow ------------------------------------------------------------------------


async def start_zoom_connect(integration, return_url=None):
    """The consent URL for the signed-in user's own Zoom account. Who the tokens land on is
    held server-side against a single-use state, never in the URL."""
    state, challenge = await issue_state(_CONNECT_PURPOSE, return_url=safe_return_url(return_url))
    params = {
        "response_type": "code",
        "client_id": integration.zoom_client_id,
        "redirect_uri": await _redirect_uri(),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return ZOOM_AUTH_URL + "?" + urllib.parse.urlencode(params)


async def complete_zoom_connect(code, state):
    """The /zoom_auth callback: redeem the state (it must be this user's own), exchange the
    code, and store the tokens — and the Zoom user id a deauthorization will name — on THIS
    user, never on one the browser names. Returns where to send the browser."""
    saved = await consume_state(_CONNECT_PURPOSE, state)
    integration = await active_zoom_integration()
    if not integration:
        raise UserError(t("Zoom is not set up. Add the Zoom Client ID and Client Secret under Integrations first."))
    tokens = await post_token(integration, {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": await _redirect_uri(),
        "code_verifier": saved["verifier"],
    })
    status, me = await zoom_api("GET", "/users/me", tokens["access_token"])
    if status != 200 or not me:
        raise UserError(t("Zoom signed you in but did not say which account it was: {reason}",
                          reason=api_error_message(status, me)))
    user = await get_model("User").filter(id=env_ctx.get().user_id).first()
    if not user:
        raise UserError(t("No user record found for the current session."))
    with elevate():
        await user.update(zoom_user_id=str(me.get("id") or ""), **_token_vals(tokens))
    return saved.get("return_url") or "/"


async def revoke_zoom_token(integration, access_token):
    """Tell Zoom to revoke a token. Best effort: a disconnect forgets the tokens locally
    whatever Zoom answers, so a failure here is only logged."""
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
            resp = await client.post(
                ZOOM_REVOKE_URL, data={"token": access_token},
                headers={"Authorization": _basic_auth(integration)},
            )
        if resp.status_code != 200:
            logger.warning("Zoom token revoke answered HTTP %s", resp.status_code)
    except httpx.HTTPError as exc:
        logger.warning("Zoom token revoke failed: %s", type(exc).__name__)
