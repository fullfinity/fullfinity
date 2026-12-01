# SPDX-License-Identifier: Apache-2.0
"""Two-way Google Calendar sync (Calendar API v3) for each person who connects their own.

Push: creating, editing or deleting a meeting writes the matching event to the acting user's
chosen calendar. A meeting marked as a video call whose provider is Google Meet gets its Meet
link from the event Google creates for it. Pull: an incremental sync on Google's
`syncToken` brings changes made in Google back — new events, edits and cancellations — page by
page, per user, from a cron as well as the Sync button. Free/busy feeds booking availability.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone, timedelta
from urllib.parse import quote

import httpx

from fullfinity.engine.base import *

from ._google import (
    resolve_calendar_token,
    start_calendar_connect,
    HTTP_TIMEOUT_S,
)

logger = logging.getLogger(__name__)

CALENDAR_API = "https://www.googleapis.com/calendar/v3"
_IDENTIFIER = "integration_google"
# How far back the first pull reaches; afterwards the sync token carries every change.
_FIRST_SYNC_DAYS = 30
_MAX_ATTEMPTS = 4
_MAX_RETRY_WAIT_S = 30.0
# What an edit must touch to be worth a round trip to Google. Bookkeeping writes (reminder
# flags, RSVP tallies) say nothing the calendar shows.
_PUSH_FIELDS = frozenset({"name", "description", "start_time", "end_time", "attendees", "location"})
_MEET = "Google Meet"


def _google_configured(integration):
    """True when this deployment has a Google Cloud app registered.

    That — not a toggle — is what decides whether calendar sync can do anything: without a
    client id and secret there is no app to authorize against, and with them there is nothing
    an extra on/off flag adds. It also keeps one credential pair governing both capabilities,
    the same way Microsoft 365 works.
    """
    return bool(integration and integration.google_client_id and integration.google_client_secret)


async def _active_integration():
    # Whether a provider is configured is system plumbing — probe it under elevate() so an
    # ordinary user's calendar edit isn't ACL-gated on Integration.
    with elevate():
        integration = await get_model("Integration").filter(identifier=_IDENTIFIER).first()
    return integration if _google_configured(integration) else None


async def _google_mapping(integration, meeting_id):
    """The Google event already mirroring this meeting, if there is one."""
    with elevate():
        return await get_model("IntegrationMapper").filter(
            integration=integration, local_id=str(meeting_id)
        ).first()


def _is_rate_limited(resp) -> bool:
    if resp.status_code == 429:
        return True
    if resp.status_code != 403:
        return False
    try:
        reasons = {e.get("reason") for e in (resp.json().get("error") or {}).get("errors") or []}
    except ValueError:
        return False
    return bool(reasons & {"rateLimitExceeded", "userRateLimitExceeded"})


async def gcal(method, path, access_token, *, json_body=None, params=None):
    """One Calendar API call with a timeout; rate limiting (429, or 403 rateLimitExceeded) is
    retried with exponential backoff as Google asks. Returns (status, json_or_None); status 0
    when Google could not be reached."""
    url = path if path.startswith("http") else f"{CALENDAR_API}{path}"
    headers = {"Authorization": f"Bearer {access_token}"}
    resp = None
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
        for attempt in range(_MAX_ATTEMPTS):
            try:
                resp = await client.request(method, url, headers=headers, json=json_body, params=params)
            except httpx.HTTPError as exc:
                logger.warning("Google Calendar %s %s failed: %s", method, path.split("?")[0], type(exc).__name__)
                return 0, None
            if _is_rate_limited(resp) and attempt < _MAX_ATTEMPTS - 1:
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


def gcal_error_message(status, data) -> str:
    """A short, user-facing reason for a failed Calendar call — Google's own `error.message`
    (plain language) trimmed, never the raw body."""
    if status == 0:
        return t("Google Calendar could not be reached.")
    if status == 401:
        return t("Google no longer accepts your calendar connection. Reconnect it under My Profile.")
    message = ((data or {}).get("error") or {}).get("message") if isinstance(data, dict) else None
    if message:
        return message[:200]
    return t("Google Calendar answered HTTP {status}.", status=status)


def _rfc3339(dt):
    """Meeting times are stored as naive UTC; Google wants RFC 3339 with an offset."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_google_time(slot):
    """A Google {dateTime|date} as naive UTC. An all-day event's date is its midnight."""
    if not slot:
        return None
    value = slot.get("dateTime")
    if value:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt.replace(microsecond=0)
    if slot.get("date"):
        return datetime.fromisoformat(slot["date"])
    return None


class GoogleUserInherit(Model):
    _verbose_name = "Google User Inherit"
    __inherit__ = "User"

    google_access_token = Encrypted(description="Google Access Token")
    google_refresh_token = Encrypted(description="Google Refresh Token")
    google_token_expiry = Datetime(description="Google Token Expiry")
    # Google's incremental-sync cursor for this user's calendar: an opaque token that yields
    # only what changed since the last pull, cancellations included.
    google_calendar_sync_token = Text(description="Google Calendar Sync Token")
    google_calendar_id = Char(
        max_length=255,
        default="primary",
        description="Google Calendar",
        hint="Which Google calendar to sync — a calendar ID, or 'primary' for the user's default.",
    )


class GoogleMeetConfiguration(Model):
    _verbose_name = "Google Meet Configuration"
    __inherit__ = "Configuration"
    _selection_add = {"meeting_video_provider": [_MEET]}


class GoogleCalendar(Model):
    _verbose_name = "Google Calendar"
    __inherit__ = "Meeting"

    @staticmethod
    async def resolve_attendees(event_attendees):
        """Map attendees ({name, email}) to Contact ids, reusing a contact by email and
        creating the ones that don't exist. An attendee without an email is skipped — there
        is nothing to match or invite."""
        Contact = get_model("Contact")
        attendees = []
        for event_attendee in event_attendees:
            email = event_attendee.get("email")
            if not email:
                continue
            name = event_attendee.get("name")
            if not name or name == "No Name":
                name = email
            contact = await Contact.filter(email=email).first()
            if not contact:
                contact = (await Contact.create(name=name, email=email))[0]
            attendees.append(contact.id)
        return attendees

    # ---- Push: Fullfinity Meeting -> Google ---------------------------------------------

    async def _google_event_body(self, with_conference):
        await self.fetch_related("attendees")
        body = {
            "summary": self.name,
            "description": self.description or "",
            "start": {"dateTime": _rfc3339(self.start_time)},
            "end": {"dateTime": _rfc3339(self.end_time)},
            "attendees": [{"email": a.email, "displayName": a.name} for a in (self.attendees or []) if a.email],
        }
        if self.location:
            body["location"] = self.location
        if with_conference:
            # Google ignores a repeated requestId, so each new conference gets its own.
            body["conferenceData"] = {
                "createRequest": {"conferenceSolutionKey": {"type": "hangoutsMeet"}, "requestId": uuid.uuid4().hex}
            }
        return body

    async def _push_google(self, user, access_token, integration, remote_id=None, with_meet=False):
        """Create (no `remote_id`) or update the Google event mirroring this meeting, and
        return its Meet link (None when it has none). `with_meet` asks Google to add one."""
        calendar = quote(user.google_calendar_id or "primary", safe="")
        body = await self._google_event_body(with_conference=with_meet)
        params = {"sendUpdates": "none", "conferenceDataVersion": 1 if with_meet else 0}
        if remote_id:
            status, event = await gcal("PATCH", f"/calendars/{calendar}/events/{quote(remote_id, safe='')}",
                                       access_token, json_body=body, params=params)
            if status == 404 or status == 410:
                # Deleted on Google's side — recreate rather than fail the save.
                remote_id = None
        if not remote_id:
            status, event = await gcal("POST", f"/calendars/{calendar}/events", access_token,
                                       json_body=body, params=params)
            if status in (200, 201) and event:
                with elevate():
                    mapper = get_model("IntegrationMapper")
                    stale = await mapper.filter(integration=integration, local_id=str(self.id)).all()
                    for row in stale:
                        await row.delete()
                    await mapper.create(local_id=str(self.id), remote_id=event.get("id"),
                                        model="Meeting", integration=integration.id)
        if status not in (200, 201) or not event:
            raise UserError(t("Google Calendar did not accept the meeting: {reason}",
                              reason=gcal_error_message(status, event)))
        return event.get("hangoutLink")

    # ---- Video link: Google Meet ----------------------------------------------------------

    async def _automatic_video_provider(self):
        if await self._google_meet_token(await self._video_link_user()):
            return _MEET
        return await super()._automatic_video_provider()

    async def _google_meet_token(self, user):
        """A Calendar token for `user` when Google is set up and they have connected —
        None otherwise. Elevated: the organizer's stored token is read (and refreshed)
        whoever is saving."""
        if not user or not await _active_integration():
            return None
        with elevate():
            return await resolve_calendar_token(user)

    async def _create_video_link(self, provider):
        if provider != _MEET:
            return await super()._create_video_link(provider)
        integration = await _active_integration()
        if not integration:
            raise UserError(t(
                "Google Meet links need the Google integration, which is not set up. Set it up, "
                "or choose another video provider under Meetings → Setup."
            ))
        user = await self._video_link_user()
        access_token = await self._google_meet_token(user)
        if not access_token:
            raise UserError(t(
                "A Google Meet link is created in the organizer's Google calendar, and {name} has "
                "not connected one. Connect it under My Profile, or set the video provider to "
                "Automatic under Meetings → Setup.",
                name=user.name if user else t("the organizer"),
            ))
        mapping = await _google_mapping(integration, self.id)
        link = await self._push_google(
            user, access_token, integration,
            remote_id=mapping.remote_id if mapping else None, with_meet=True,
        )
        if not link:
            raise UserError(t("Google Calendar saved the meeting but did not return a Meet link."))
        return link

    async def create(cls, records):
        result = await super().create(records)
        integration = await _active_integration()
        user = env_ctx.get().user
        if not integration or not user:
            return result
        access_token = await resolve_calendar_token(user)
        if not access_token:
            return result
        for instance in result:
            if instance.ctx.get("from_google", False):
                continue
            # Already pushed when its Meet link was created, before the invitations.
            if await _google_mapping(integration, instance.id):
                continue
            await instance._push_google(user, access_token, integration)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        integration = await _active_integration()
        user = env_ctx.get().user
        if not integration or not user:
            return result
        if any(r.ctx.get("from_google", False) for r in records) or not (set(vals) & _PUSH_FIELDS):
            return result
        access_token = await resolve_calendar_token(user)
        if not access_token:
            return result
        for record in records:
            mapping = await _google_mapping(integration, record.id)
            await record._push_google(user, access_token, integration, remote_id=mapping.remote_id if mapping else None)
        return result

    async def delete(cls, records):
        """Delete meetings and remove their mirrored Google events."""
        integration = await _active_integration()
        pending = []
        if integration:
            for record in records:
                if record.ctx.get("from_google", False):
                    continue
                with elevate():
                    mapping = await get_model("IntegrationMapper").filter(
                        integration=integration, local_id=str(record.id)
                    ).first()
                if mapping:
                    pending.append(mapping)

        result = await super().delete(records)

        user = env_ctx.get().user
        if pending and user:
            access_token = await resolve_calendar_token(user)
            if access_token:
                calendar = quote(user.google_calendar_id or "primary", safe="")
                for mapping in pending:
                    status, data = await gcal(
                        "DELETE", f"/calendars/{calendar}/events/{quote(mapping.remote_id, safe='')}",
                        access_token, params={"sendUpdates": "none"},
                    )
                    # 404/410: already gone on Google's side — the outcome we wanted.
                    if status not in (200, 204, 404, 410):
                        logger.warning("Google Calendar delete failed: %s", gcal_error_message(status, data))
                    with elevate():
                        await mapping.delete()
        return result

    # ---- Free/busy ------------------------------------------------------------------------

    async def get_busy_intervals(cls, user, date_from, date_to):
        """Extend the base busy set (the user's local meetings) with their Google
        Calendar busy times via the freeBusy API, so booking flows avoid conflicts
        the user keeps outside Fullfinity. Falls back to the base result on any
        missing token / API error — availability degrades gracefully, never breaks."""
        bands = await super().get_busy_intervals(user, date_from, date_to)
        if user is None or not date_from or not date_to:
            return bands
        if not await _active_integration():
            return bands
        access_token = await resolve_calendar_token(user)
        if not access_token:
            return bands
        calendar_id = user.google_calendar_id or "primary"
        body = {
            "timeMin": _rfc3339(cls._to_naive_utc(date_from)),
            "timeMax": _rfc3339(cls._to_naive_utc(date_to)),
            "items": [{"id": calendar_id}],
        }
        status, data = await gcal("POST", "/freeBusy", access_token, json_body=body)
        if status != 200 or not data:
            return bands
        cal = (data.get("calendars") or {}).get(calendar_id) or {}
        for slot in cal.get("busy", []):
            s = cls._to_naive_utc(slot.get("start"))
            e = cls._to_naive_utc(slot.get("end"))
            if s and e:
                bands.append((s, e))
        return cls.merge_intervals(bands)

    # ---- Pull: Google -> Fullfinity (incremental) -----------------------------------------

    async def sync_google_calendar(cls, user=None, auth_redirect=True):
        """Pull the user's Google Calendar changes since the last sync. Connects first (a
        consent URL) when the user hasn't. `auth_redirect=False` is the background form: it
        no-ops for an unconnected user and logs, rather than raises, on a failure."""
        integration = await _active_integration()
        if not integration:
            # A background sweep legitimately no-ops when the provider is off, but someone
            # who just pressed Sync is owed a reason.
            if auth_redirect:
                raise UserError(t("Google Calendar is not set up. Add the Google Client ID and Client Secret under Integrations first."))
            return True

        env = env_ctx.get()
        if user is None:
            user = await get_model("User").filter(id=env.user_id).first()
        if not user:
            raise UserError(t("No user record found for the current session."))

        from fullfinity.engine.environment import is_live

        if not await is_live():
            # A background sweep never gets here (jobs are paused in a copy); a Sync press is
            # owed the reason, not an offer to connect an account the copy may not use.
            raise UserError(t("This database is a copy, so it does not sync with real calendars."))

        access_token = await resolve_calendar_token(user)
        if not access_token:
            if not auth_redirect or user.id != env.user_id:
                # A consent authorizes whoever completes it, so it can only be started for
                # the signed-in user's own calendar.
                return True
            return {"type": "url", "url": await start_calendar_connect(integration, get_request_ctx("current_url"))}

        calendar = quote(user.google_calendar_id or "primary", safe="")
        sync_token = user.google_calendar_sync_token
        params = {"singleEvents": "true", "showDeleted": "true", "maxResults": 250}
        if sync_token:
            params["syncToken"] = sync_token
        else:
            params["timeMin"] = _rfc3339(datetime.now(timezone.utc) - timedelta(days=_FIRST_SYNC_DAYS))

        next_sync_token = None
        while True:
            status, data = await gcal("GET", f"/calendars/{calendar}/events", access_token, params=params)
            if status == 410 and sync_token:
                # The sync token expired: Google asks for a fresh full sync.
                with elevate():
                    await user.update(google_calendar_sync_token=None)
                return await cls.sync_google_calendar(user=user, auth_redirect=False)
            if status != 200 or not data:
                reason = gcal_error_message(status, data)
                logger.error("Google Calendar sync failed for user %s: %s", user.id, reason)
                if auth_redirect:
                    raise UserError(t("Google Calendar sync failed: {reason}", reason=reason))
                return True
            for event in data.get("items", []):
                await cls._apply_google_event(event, integration)
            if data.get("nextPageToken"):
                params["pageToken"] = data["nextPageToken"]
                continue
            next_sync_token = data.get("nextSyncToken")
            break

        if next_sync_token:
            with elevate():
                await user.update(google_calendar_sync_token=next_sync_token)
        return True

    async def _apply_google_event(cls, event, integration):
        remote_id = event.get("id")
        if not remote_id:
            return
        Meeting = get_model("Meeting")
        with elevate():
            mapping = await get_model("IntegrationMapper").filter(
                integration=integration, remote_id=remote_id
            ).first()

        if event.get("status") == "cancelled":
            if mapping:
                with elevate():
                    existing = await Meeting.filter(id=int(mapping.local_id)).first()
                    if existing:
                        await existing.with_ctx(from_google=True).delete()
                    await mapping.delete()
            return

        start = _parse_google_time(event.get("start"))
        end = _parse_google_time(event.get("end"))
        if not start or not end:
            return
        vals = {
            "name": event.get("summary") or t("(No title)"),
            "description": event.get("description") or "",
            "start_time": start,
            "end_time": end,
            "all_day": bool((event.get("start") or {}).get("date")),
            "meeting_link": event.get("hangoutLink"),
        }
        if event.get("location"):
            vals["location"] = event["location"][:255]
        attendee_ids = await cls.resolve_attendees(
            [{"name": a.get("displayName"), "email": a.get("email")} for a in event.get("attendees", [])]
        )
        if attendee_ids:
            vals["attendees"] = [["set", attendee_ids]]

        with elevate():
            if mapping:
                existing = await Meeting.filter(id=int(mapping.local_id)).first()
                if existing:
                    await existing.with_ctx(from_google=True).update(**vals)
                    return
                await mapping.delete()
            created = await Meeting.create(ctx={"from_google": True}, **vals)
            await get_model("IntegrationMapper").create(
                local_id=str(created[0].id), remote_id=remote_id, model="Meeting", integration=integration.id
            )

    async def sync_all_google_calendars(cls):
        """Cron entry: pull every connected user's Google Calendar, each user in its own
        savepoint so one broken connection never stops the rest."""
        if not await _active_integration():
            return
        users = await get_model("User").filter(google_refresh_token__isnotnull=True).all()
        for user in users or []:
            try:
                async with savepoint():
                    await cls.sync_google_calendar(user=user, auth_redirect=False)
            except Exception as e:
                logger.error("Google Calendar sync failed for user %s: %s", user.id, type(e).__name__)
