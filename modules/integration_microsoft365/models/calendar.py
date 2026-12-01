# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from datetime import datetime, timezone, timedelta

from ._microsoft import microsoft_integration
from ._graph import (
    resolve_user_token,
    start_calendar_connect,
    build_event_body,
    parse_graph_dt,
    graph_error_message,
    _graph,
)

_IDENTIFIER = "integration_microsoft365"
# What an edit must touch to be worth a round trip to Graph. Bookkeeping writes (reminder
# flags, RSVP tallies) say nothing the calendar shows.
_PUSH_FIELDS = frozenset({"name", "description", "start_time", "end_time", "attendees", "location"})
_TEAMS = "Microsoft Teams"


class MicrosoftCalendarUser(Model):
    """Per-user Microsoft Graph calendar credentials (separate from the mail tokens, which
    live on the mail-server records)."""

    _verbose_name = "Microsoft Calendar User"
    __inherit__ = "User"

    microsoft_access_token = Encrypted(description="Microsoft Calendar Access Token")
    microsoft_refresh_token = Encrypted(description="Microsoft Calendar Refresh Token")
    microsoft_calendar_token_expiry = Datetime(description="Microsoft Calendar Token Expiry")
    # The Graph delta link — an opaque URL that yields only the changes since the last sync
    # (including removals). Stored per user; long, so Text.
    microsoft_calendar_delta_link = Text(description="Microsoft Calendar Delta Link")


async def _active_integration():
    # Whether a calendar-sync provider is configured is system plumbing — probe it under
    # elevate() so an ordinary user editing their own meeting isn't ACL-gated on Integration.
    with elevate():
        integ = await get_model("Integration").filter(identifier=_IDENTIFIER).first()
    # Registered Azure app, not a toggle: without credentials there is nothing to authorize
    # against, and with them an extra on/off flag adds nothing.
    if not integ or not integ.microsoft_client_id or not integ.microsoft_client_secret:
        return None
    return integ


async def _microsoft_mapping(integration, meeting_id):
    """The Outlook event already mirroring this meeting, if there is one."""
    with elevate():
        return await get_model("IntegrationMapper").filter(
            integration=integration, local_id=str(meeting_id)
        ).first()


async def _resolve_attendees(event_attendees):
    """Map Graph attendees to Contact ids, creating contacts that don't exist yet."""
    Contact = get_model("Contact")
    ids = []
    for att in event_attendees:
        addr = (att.get("emailAddress") or {})
        email = addr.get("address")
        name = addr.get("name") or email
        if not email:
            continue
        contact = await Contact.filter(email=email).first()
        if not contact:
            contact = await Contact.create(name=name, email=email)  # RecordList; .id delegates
        ids.append(contact.id)
    return ids


class MicrosoftTeamsConfiguration(Model):
    _verbose_name = "Microsoft Teams Configuration"
    __inherit__ = "Configuration"
    _selection_add = {"meeting_video_provider": [_TEAMS]}


class MicrosoftCalendar(Model):
    _verbose_name = "Microsoft Calendar"
    __inherit__ = "Meeting"

    # ---- Push: Fullfinity Meeting -> Outlook -------------------------------------------
    # Both return the event's Teams join link (None when it has none). `teams` asks Outlook
    # to make the event a Teams meeting; leaving it out of an update keeps what it is.

    async def _push_create(self, user, access_token, integration, teams=False):
        await self.fetch_related("attendees")
        attendees = [{"name": a.name, "email": a.email} for a in (self.attendees or [])]
        body = build_event_body(
            self.name, self.description, self.start_time, self.end_time, attendees,
            location=self.location, teams=teams,
        )
        status, event = await _graph("POST", "/me/events", access_token, json_body=body)
        if status not in (200, 201) or not event:
            raise UserError(t("Outlook did not accept the meeting: {reason}", reason=graph_error_message(status, event)))
        with elevate():
            await get_model("IntegrationMapper").create(
                local_id=str(self.id), remote_id=event.get("id"), model="Meeting", integration=integration.id
            )
        return (event.get("onlineMeeting") or {}).get("joinUrl")

    async def _push_update(self, remote_id, access_token, teams=False):
        await self.fetch_related("attendees")
        attendees = [{"name": a.name, "email": a.email} for a in (self.attendees or [])]
        body = build_event_body(
            self.name, self.description, self.start_time, self.end_time, attendees,
            location=self.location, teams=teams,
        )
        status, event = await _graph("PATCH", f"/me/events/{remote_id}", access_token, json_body=body)
        if status not in (200, 201):
            raise UserError(t("Outlook did not accept the change: {reason}", reason=graph_error_message(status, event)))
        return ((event or {}).get("onlineMeeting") or {}).get("joinUrl")

    # ---- Video link: Microsoft Teams ------------------------------------------------------

    async def _automatic_video_provider(self):
        if await self._teams_token(await self._video_link_user()):
            return _TEAMS
        return await super()._automatic_video_provider()

    async def _teams_token(self, user):
        """A Graph token for `user` when Microsoft 365 is set up and they have connected —
        None otherwise. Elevated: the organizer's stored token is read (and refreshed)
        whoever is saving."""
        if not user or not await _active_integration():
            return None
        with elevate():
            return await resolve_user_token(user)

    async def _create_video_link(self, provider):
        if provider != _TEAMS:
            return await super()._create_video_link(provider)
        integration = await _active_integration()
        if not integration:
            raise UserError(t(
                "Microsoft Teams links need the Microsoft 365 integration, which is not set up. "
                "Set it up, or choose another video provider under Meetings → Setup."
            ))
        user = await self._video_link_user()
        access_token = await self._teams_token(user)
        if not access_token:
            raise UserError(t(
                "A Teams link is created in the organizer's Outlook calendar, and {name} has not "
                "connected one. Connect it under My Profile, or set the video provider to "
                "Automatic under Meetings → Setup.",
                name=user.name if user else t("the organizer"),
            ))
        mapping = await _microsoft_mapping(integration, self.id)
        if mapping:
            link = await self._push_update(mapping.remote_id, access_token, teams=True)
        else:
            link = await self._push_create(user, access_token, integration, teams=True)
        if not link:
            raise UserError(t(
                "Outlook saved the meeting but did not return a Teams link. Teams meetings need a "
                "work or school Microsoft 365 account."
            ))
        return link

    async def create(cls, records):
        result = await super().create(records)
        integration = await _active_integration()
        if not integration:
            return result
        user = env_ctx.get().user
        if not user:
            return result
        access_token = await resolve_user_token(user)
        if not access_token:
            return result
        for instance in result:
            if instance.ctx.get("from_microsoft", False):
                continue
            # Already pushed when its Teams link was created, before the invitations.
            if await _microsoft_mapping(integration, instance.id):
                continue
            await instance._push_create(user, access_token, integration)
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if not (set(vals) & _PUSH_FIELDS):
            return result
        integration = await _active_integration()
        if not integration:
            return result
        user = env_ctx.get().user
        if not user:
            return result
        access_token = await resolve_user_token(user)
        if not access_token:
            return result
        for record in records:
            if record.ctx.get("from_microsoft", False):
                continue
            mapping = await _microsoft_mapping(integration, record.id)
            if mapping:
                await record._push_update(mapping.remote_id, access_token)
            else:
                await record._push_create(user, access_token, integration)
        return result

    async def delete(cls, records):
        integration = await _active_integration()
        pending = []
        if integration:
            for record in records:
                if record.ctx.get("from_microsoft", False):
                    continue
                with elevate():
                    mapping = (
                        await get_model("IntegrationMapper")
                        .filter(integration=integration, local_id=str(record.id))
                        .first()
                    )
                if mapping:
                    pending.append(mapping.remote_id)

        result = await super().delete(records)

        if integration and pending:
            user = env_ctx.get().user
            access_token = await resolve_user_token(user) if user else None
            if access_token:
                for remote_id in pending:
                    await _graph("DELETE", f"/me/events/{remote_id}", access_token)
                    with elevate():
                        m = (
                            await get_model("IntegrationMapper")
                            .filter(integration=integration, remote_id=remote_id)
                            .first()
                        )
                        if m:
                            await m.delete()
        return result

    # ---- Free/busy: extend availability with the user's Outlook calendar ----------------

    async def get_busy_intervals(cls, user, date_from, date_to):
        bands = await super().get_busy_intervals(user, date_from, date_to)
        if user is None or not date_from or not date_to:
            return bands
        integration = await _active_integration()
        if not integration:
            return bands
        access_token = await resolve_user_token(user)
        if not access_token or not user.email:
            return bands

        Meeting = get_model("Meeting")
        df = Meeting._to_naive_utc(date_from)
        dt = Meeting._to_naive_utc(date_to)
        body = {
            "schedules": [user.email],
            "startTime": {"dateTime": df.replace(microsecond=0).isoformat(), "timeZone": "UTC"},
            "endTime": {"dateTime": dt.replace(microsecond=0).isoformat(), "timeZone": "UTC"},
            "availabilityViewInterval": 30,
        }
        try:
            status, data = await _graph("POST", "/me/calendar/getSchedule", access_token, json_body=body)
            if status != 200 or not data:
                return bands
        except Exception:
            return bands
        for sched in data.get("value", []):
            for item in sched.get("scheduleItems", []):
                s = parse_graph_dt(item.get("start"))
                e = parse_graph_dt(item.get("end"))
                if s and e:
                    bands.append((s, e))
        return cls.merge_intervals(bands)

    # ---- Pull: Outlook -> Fullfinity (delta) --------------------------------------------

    async def sync_microsoft_calendar(cls, user=None, auth_redirect=True):
        env = env_ctx.get()
        if user is None:
            user = await get_model("User").filter(id=env.user_id).first()
        if not user:
            raise UserError(t("No user record found for the current request"))

        integration = await _active_integration()
        if not integration:
            # Same reasoning as the Google path: a background sweep no-ops quietly, but an
            # explicit Sync press must say why nothing happened.
            if auth_redirect:
                raise UserError(
                    t("Microsoft 365 is not switched on. Enable it under Integrations, then sync again.")
                )
            return True

        from fullfinity.engine.environment import is_live

        if not await is_live():
            # A background sweep never gets here (jobs are paused in a copy); a Sync press is
            # owed the reason, not an offer to connect an account the copy may not use.
            raise UserError(t("This database is a copy, so it does not sync with real calendars."))

        access_token = await resolve_user_token(user)
        if not access_token:
            # Not connected — start the OAuth consent flow (or no-op for a background sync).
            if not auth_redirect:
                return True
            integ = await microsoft_integration()
            if not integ.microsoft_client_id or not integ.microsoft_client_secret:
                raise UserError(t("Set the Microsoft 365 Client ID and Client Secret on the integration first."))
            if user.id != env.user_id:
                # A consent authorizes whoever completes it, so it can only be started for
                # the signed-in user's own calendar.
                return True
            return {"type": "url", "url": await start_calendar_connect(integ, get_request_ctx("current_url"))}

        # Incremental delta: stored link if we have one, else a first-run window.
        url = user.microsoft_calendar_delta_link
        if not url:
            now = datetime.now(timezone.utc)
            # 'Z', not isoformat()'s '+00:00': a raw '+' in a query string reads as a space,
            # and Graph rejects the window.
            start = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
            end = (now + timedelta(days=180)).strftime("%Y-%m-%dT%H:%M:%SZ")
            url = f"/me/calendarView/delta?startDateTime={start}&endDateTime={end}"

        Meeting = get_model("Meeting")
        delta_link = None
        while url:
            status, data = await _graph("GET", url, access_token)
            if status == 410 and user.microsoft_calendar_delta_link:
                # The delta token expired (Graph answers 410 Gone, syncStateNotFound): start
                # a fresh window rather than failing every sync from now on.
                with elevate():
                    await user.update(microsoft_calendar_delta_link=None)
                return await cls.sync_microsoft_calendar(user=user, auth_redirect=False)
            if status != 200 or not data:
                logger.error(
                    "Microsoft calendar sync failed for user %s: %s", user.id, graph_error_message(status, data)
                )
                if auth_redirect:
                    raise UserError(t("Outlook calendar sync failed: {reason}", reason=graph_error_message(status, data)))
                break
            for item in data.get("value", []):
                await cls._apply_remote_event(item, integration, Meeting)
            if data.get("@odata.nextLink"):
                url = data["@odata.nextLink"]
            else:
                delta_link = data.get("@odata.deltaLink")
                url = None

        if delta_link:
            with elevate():
                await user.update(microsoft_calendar_delta_link=delta_link)
        return True

    async def _apply_remote_event(cls, item, integration, Meeting):
        remote_id = item.get("id")
        if not remote_id:
            return
        with elevate():
            mapping = (
                await get_model("IntegrationMapper")
                .filter(integration=integration, remote_id=remote_id)
                .first()
            )
        # A removed event: delete the mirrored meeting if we created one.
        if item.get("@removed"):
            if mapping:
                with elevate():
                    existing = await Meeting.filter(id=int(mapping.local_id)).first()
                    if existing:
                        await existing.delete(ctx={"from_microsoft": True})
                    await mapping.delete()
            return

        start = parse_graph_dt(item.get("start"))
        end = parse_graph_dt(item.get("end"))
        if not start or not end:
            return
        vals = {
            "name": item.get("subject") or "(No title)",
            "description": item.get("bodyPreview") or "",
            "start_time": start,
            "end_time": end,
            "meeting_link": (item.get("onlineMeeting") or {}).get("joinUrl"),
        }
        attendee_ids = await _resolve_attendees(item.get("attendees", []))
        if attendee_ids:
            vals["attendees"] = [["set", attendee_ids]]

        with elevate():
            if mapping:
                existing = await Meeting.filter(id=int(mapping.local_id)).first()
                if existing:
                    await existing.update(ctx={"from_microsoft": True}, **vals)
            else:
                created = await Meeting.create(ctx={"from_microsoft": True}, **vals)
                if created:
                    await get_model("IntegrationMapper").create(
                        local_id=str(created.id), remote_id=remote_id, model="Meeting", integration=integration.id
                    )

    async def sync_all_microsoft_calendars(cls):
        """Cron entry: pull every connected user's Outlook calendar."""
        integration = await _active_integration()
        if not integration:
            return
        users = await get_model("User").filter(microsoft_refresh_token__isnotnull=True).all()
        for user in users or []:
            # One user's pass per savepoint: a failure half-way (or a database error) is rolled
            # back for that user alone instead of poisoning everyone else's sync.
            try:
                async with savepoint():
                    await cls.sync_microsoft_calendar(user=user, auth_redirect=False)
            except Exception as e:
                logger.error("Microsoft calendar sync failed for user %s: %s", user.id, type(e).__name__)
