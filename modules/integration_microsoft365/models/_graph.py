# SPDX-License-Identifier: Apache-2.0
"""Microsoft Graph calendar helpers (per-user OAuth + event CRUD + free/busy + delta pull).

Calendar sync authenticates as the **user** against Microsoft Graph, which is a different
resource audience than the Outlook SMTP/IMAP mail scopes — an Azure v2 access token is issued
for a single resource, so the calendar token is separate from the mail tokens and lives on the
User. The Azure app registration (client id/secret/tenant) is shared with mail.

Prefixed with `_` so discovery does not treat it as a model file.
"""

import asyncio
import logging
from datetime import datetime, timezone, timedelta

import httpx
from dateutil.parser import isoparse

from fullfinity.engine.base import *

from ._microsoft import (
    microsoft_integration, build_authorize_url, post_token, HTTP_TIMEOUT_S,
)
from ._oauth_state import issue_state, consume_state, safe_return_url

logger = logging.getLogger(__name__)

GRAPH_BASE = "https://graph.microsoft.com/v1.0"

# Graph calendar scopes (Graph resource audience — never mixed with the Outlook mail scopes).
CALENDAR_SCOPES = "https://graph.microsoft.com/Calendars.ReadWrite offline_access openid email profile"

_EXPIRY_SKEW = timedelta(seconds=60)
_CALENDAR_PURPOSE = "calendar"
# Graph throttles with 429 (and 503 under load) and says how long to wait in Retry-After.
_MAX_ATTEMPTS = 4
_MAX_RETRY_WAIT_S = 30.0


async def calendar_redirect_uri():
    return f"{(await get_param('base_url') or '').rstrip('/')}/microsoft_calendar_auth"


async def start_calendar_connect(integ, return_url=None):
    """The consent URL for the signed-in user's own calendar. Which user the tokens belong to
    is the user who started it — kept server-side, never read back from the browser."""
    state, challenge = await issue_state(_CALENDAR_PURPOSE, return_url=safe_return_url(return_url))
    return build_authorize_url(integ, await calendar_redirect_uri(), CALENDAR_SCOPES, state, challenge)


async def complete_calendar_connect(code, state):
    """The /microsoft_calendar_auth callback: redeem the state (it must be this user's own),
    exchange the code with its PKCE verifier, and store the Graph tokens on this user."""
    saved = await consume_state(_CALENDAR_PURPOSE, state)
    integ = await microsoft_integration()
    tokens = await post_token(integ, {
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": await calendar_redirect_uri(),
        "scope": CALENDAR_SCOPES,
        "code_verifier": saved["verifier"],
    })
    user = await get_model("User").filter(id=env_ctx.get().user_id).first()
    if not user:
        raise UserError(t("No user record found for the current session."))
    with elevate():
        await user.update(
            microsoft_access_token=tokens.get("access_token"),
            microsoft_refresh_token=tokens.get("refresh_token"),
            microsoft_calendar_token_expiry=datetime.now(timezone.utc)
            + timedelta(seconds=int(tokens.get("expires_in", 3600))),
            # Reset so the next sync starts a fresh delta window for this mailbox.
            microsoft_calendar_delta_link=None,
        )
    return saved.get("return_url") or "/"


async def resolve_user_token(user):
    """A valid Graph access token for `user`, refreshing the stored per-user calendar token
    when needed (Microsoft rotates the refresh token, so the new one is persisted). None when
    the user hasn't connected their calendar or the refresh fails."""
    # Only the live database: a copy of the database never reaches a user's real calendar. Returning no
    # token is how every caller already reads "not connected" — a meeting saved in a copy is
    # simply not mirrored — and it also stops a copy from rotating the stored refresh token.
    from fullfinity.engine.environment import is_live

    if not await is_live():
        return None
    now = datetime.now(timezone.utc)
    expiry = user.microsoft_calendar_token_expiry
    if expiry is not None and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)

    if user.microsoft_access_token and expiry and expiry > now + _EXPIRY_SKEW:
        return user.microsoft_access_token

    if not user.microsoft_refresh_token:
        return None

    integ = await microsoft_integration()
    try:
        data = await post_token(integ, {
            "refresh_token": user.microsoft_refresh_token,
            "grant_type": "refresh_token",
            "scope": CALENDAR_SCOPES,
        })
    except UserError as exc:
        logger.error("Microsoft calendar token refresh failed for user %s: %s", user.id, exc)
        return None

    vals = {
        "microsoft_access_token": data["access_token"],
        "microsoft_calendar_token_expiry": now + timedelta(seconds=int(data.get("expires_in", 3600))),
    }
    if data.get("refresh_token"):
        vals["microsoft_refresh_token"] = data["refresh_token"]
    with elevate():
        await user.update(**vals)
    return data["access_token"]


def _retry_wait(resp, attempt) -> float:
    try:
        wait = float(resp.headers.get("Retry-After") or 0)
    except ValueError:
        wait = 0
    return min(_MAX_RETRY_WAIT_S, wait or 2 ** attempt)


async def _graph(method, path_or_url, access_token, *, json_body=None, params=None):
    """Issue a Graph request. `path_or_url` may be a relative path or an absolute Graph URL
    (delta/next links come back absolute). Throttling (429) and 503 are retried after the
    Retry-After Graph sends. Returns (status, parsed_json_or_None); a network failure is
    status 0."""
    url = path_or_url if path_or_url.startswith("http") else f"{GRAPH_BASE}{path_or_url}"
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    resp = None
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
        for attempt in range(_MAX_ATTEMPTS):
            try:
                resp = await client.request(method, url, headers=headers, json=json_body, params=params)
            except httpx.HTTPError as exc:
                logger.warning("Microsoft Graph %s %s failed: %s", method, path_or_url.split("?")[0], type(exc).__name__)
                return 0, None
            if resp.status_code in (429, 503) and attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(_retry_wait(resp, attempt))
                continue
            break
    if resp.status_code == 204 or not resp.content:
        return resp.status_code, None
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, None


def graph_error_message(status, data) -> str:
    """A short, user-facing reason for a failed Graph call (Graph's `error.message` is plain
    language; it is trimmed, and the raw body is never shown)."""
    if status == 0:
        return t("Microsoft 365 could not be reached.")
    if status in (401, 403):
        return t("Microsoft 365 no longer accepts your calendar connection. Reconnect it under My Profile.")
    message = ((data or {}).get("error") or {}).get("message") if isinstance(data, dict) else None
    if message:
        return message[:200]
    return t("Microsoft 365 answered HTTP {status}.", status=status)


def _iso_utc(dt):
    """A Graph dateTime string in naive UTC (paired with timeZone 'UTC')."""
    if dt is None:
        return None
    if isinstance(dt, str):
        dt = isoparse(dt)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.replace(microsecond=0).isoformat()


def parse_graph_dt(slot):
    """Parse a Graph {dateTime, timeZone} into a naive-UTC datetime."""
    if not slot or not slot.get("dateTime"):
        return None
    dt = isoparse(slot["dateTime"])
    tz = slot.get("timeZone") or "UTC"
    if dt.tzinfo is None:
        # Graph gives the wall time in `timeZone`; UTC is by far the common case here since
        # we always write events in UTC. Treat a naive value as already-UTC.
        if tz.upper() == "UTC":
            return dt.replace(microsecond=0)
        try:
            from zoneinfo import ZoneInfo

            dt = dt.replace(tzinfo=ZoneInfo(tz))
        except Exception:
            return dt.replace(microsecond=0)
    return dt.astimezone(timezone.utc).replace(tzinfo=None, microsecond=0)


def build_event_body(name, description, start_dt, end_dt, attendees, location=None, teams=False):
    """A Graph event payload. `attendees` is a list of {name, email} dicts."""
    body = {
        "subject": name or "(No title)",
        "body": {"contentType": "HTML", "content": description or ""},
        "start": {"dateTime": _iso_utc(start_dt), "timeZone": "UTC"},
        "end": {"dateTime": _iso_utc(end_dt), "timeZone": "UTC"},
        "attendees": [
            {"emailAddress": {"address": a["email"], "name": a.get("name") or a["email"]}, "type": "required"}
            for a in attendees
            if a.get("email")
        ],
    }
    if location:
        body["location"] = {"displayName": location}
    if teams:
        body["isOnlineMeeting"] = True
        body["onlineMeetingProvider"] = "teamsForBusiness"
    return body
