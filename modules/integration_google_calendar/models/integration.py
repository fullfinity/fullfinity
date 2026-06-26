from fullfinity.engine.base import *
import urllib
import aiohttp
from datetime import datetime, timezone


class GoogleIntegration(Model):
    _verbose_name = "Google Integration"
    __inherit__ = "Integration"

    google_client_id = Char(description="Client ID", max_length=255)
    google_client_secret = Encrypted(description="Client Secret")

    async def enable_integration(self):
        await super(GoogleIntegration, self).enable_integration()

    async def sync_all_calendars(cls):

        users = await get_model("User").filter(google_refresh_token__isnotnull=True).all()
        if users:
            for user in users:
                await get_model("Meeting").sync_google_calendar(user=user)


class GoogleUserInherit(Model):
    _verbose_name = "Google User Inherit"
    __inherit__ = "User"

    google_access_token = Encrypted(description="Google Access Token")
    google_refresh_token = Encrypted(description="Google Refresh Token")
    google_calendar_id = Char(
        max_length=255,
        default="primary",
        description="Google Calendar",
        hint="Which Google calendar to sync — a calendar ID, or 'primary' for the user's default.",
    )


class GoogleCalendar(Model):
    _verbose_name = "Google Calendar"
    __inherit__ = "Meeting"

    google_meet_link = Boolean(description="Create Google Meet Link")

    # Function to check token validity
    @staticmethod
    async def is_token_valid(token):
        async with aiohttp.ClientSession() as session:
            url = "https://www.googleapis.com/oauth2/v1/tokeninfo"
            async with session.get(url, params={"access_token": token}) as response:
                return response.status == 200

    # Function to refresh access token
    @staticmethod
    async def refresh_google_token(refresh_token, client_id, client_secret):
        async with aiohttp.ClientSession() as session:
            url = "https://oauth2.googleapis.com/token"
            payload = {
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            }
            async with session.post(url, data=payload) as response:
                if response.status == 200:
                    return await response.json()
                return None

    @staticmethod
    async def resolve_attendees(event_attendees):
        attendees = []
        for event_attendee in event_attendees:
            name = event_attendee.get("name", None)  # Get the attendee name
            email = event_attendee.get("email", None)  # Get the attendee email
            if name == "No Name":
                name = email
            contact = await get_model("Contact").filter(email=email).first()
            if contact:
                attendees.append(contact.id)
            else:
                attendee = await get_model("Contact").create(name=name, email=email)
                attendees.append(attendee.id)
        return attendees

    async def delete_google_event(cls, user_id, calendar_id, event_id, integration_id):
        user = await get_model("User").filter(id=user_id).first()
        integration = await get_model("Integration").filter(id=integration_id).first()

        if user.google_access_token:
            is_valid = await get_model("Meeting").is_token_valid(user.google_access_token)
            if not is_valid:
                if not user.google_refresh_token:
                    return

                client_id = integration.google_client_id
                client_secret = integration.google_client_secret
                token_data = await get_model("Meeting").refresh_google_token(
                    user.google_refresh_token, client_id, client_secret
                )
                if token_data and "access_token" in token_data:
                    access_token = token_data["access_token"]
                    user.google_access_token = access_token
                    await user.save()
        url = f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events/{event_id}"
        headers = {
            "Authorization": f"Bearer {user.google_access_token}",
            "Content-Type": "application/json",
        }

        async with aiohttp.ClientSession() as session:
            async with session.delete(url, headers=headers) as response:
                if response.status == 204:  # 204 No Content indicates successful deletion
                    # Optionally, perform further operations like unlinking or updating local data
                    with elevate():
                        mapping = (
                            await get_model("IntegrationMapper")
                            .filter(remote_id=event_id, integration=integration)
                            .first()
                        )
                        if mapping:
                            await mapping.delete()
                else:
                    error_message = await response.text()
                    raise Exception(f"Failed to delete event: {error_message}")

    async def create_google_event(
        self,
        user_id,
        calendar_id,
        event_data,
        create_mapping,
        integration_id,
        model,
    ):

        user = await get_model("User").filter(id=user_id).first()
        integration = await get_model("Integration").filter(id=integration_id).first()
        url = f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"

        params = {
            "sendUpdates": "none",
            "conferenceDataVersion": 1 if self.google_meet_link else 0,
        }

        if self.google_meet_link:
            event_data["conferenceData"] = {
                "createRequest": {
                    "conferenceSolutionKey": {"type": "hangoutsMeet"},
                    "requestId": str(self.id),
                }
            }

        elif user.google_access_token:
            is_valid = await get_model("Meeting").is_token_valid(user.google_access_token)
            if not is_valid:
                if not user.google_refresh_token:
                    return

                client_id = integration.google_client_id
                client_secret = integration.google_client_secret
                token_data = await get_model("Meeting").refresh_google_token(
                    user.google_refresh_token, client_id, client_secret
                )
                if token_data and "access_token" in token_data:
                    access_token = token_data["access_token"]
                    user.google_access_token = access_token
                    await user.save()

        headers = {
            "Authorization": f"Bearer {user.google_access_token}",
            "Content-Type": "application/json",
        }
        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=event_data, params=params) as response:
                if response.status == 200:
                    event = await response.json()

                    meeting_link = event.get("hangoutLink", None)
                    if meeting_link:
                        self.meeting_link = meeting_link
                        self._ctx = {**self._ctx, "from_google": True}
                        await self.save()
                    with elevate():
                        if create_mapping:
                            await get_model("IntegrationMapper").create(
                                local_id=str(self.id),
                                remote_id=event.get("id"),
                                model=model,
                                integration=integration,
                            )
                else:
                    raise Exception(f"Failed to create event: {await response.text()}")

    async def update_google_event(
        self,
        user_id,
        calendar_id,
        event_id,
        event_data,
        create_mapping,
        integration_id,
        model,
    ):
        user = await get_model("User").filter(id=user_id).first()
        integration = await get_model("Integration").filter(id=integration_id).first()
        if user.google_access_token:
            is_valid = await get_model("Meeting").is_token_valid(user.google_access_token)
            if not is_valid:
                if not user.google_refresh_token:
                    return

                client_id = integration.google_client_id
                client_secret = integration.google_client_secret
                token_data = await get_model("Meeting").refresh_google_token(
                    user.google_refresh_token, client_id, client_secret
                )
                if token_data and "access_token" in token_data:
                    access_token = token_data["access_token"]
                    user.google_access_token = access_token
                    await user.save()

        url = f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events/{event_id}"
        headers = {
            "Authorization": f"Bearer {user.google_access_token}",
            "Content-Type": "application/json",
        }
        params = {
            "sendUpdates": "none",
            "conferenceDataVersion": 1 if self.google_meet_link else 0,
        }
        if self.google_meet_link:
            event_data["conferenceData"] = {
                "createRequest": {
                    "conferenceSolutionKey": {"type": "hangoutsMeet"},
                    "requestId": str(self.id),
                }
            }

        async with aiohttp.ClientSession() as session:
            async with session.patch(url, headers=headers, json=event_data, params=params) as response:
                if response.status == 200:
                    event = await response.json()
                    meeting_link = event.get("hangoutLink", None)
                    if meeting_link:
                        self.meeting_link = meeting_link
                        self._ctx = {**self._ctx, "from_google": True}
                        await self.save()
                    with elevate():
                        if create_mapping:
                            await get_model("IntegrationMapper").create(
                                local_id=str(self.id),
                                remote_id=event.get("id"),
                                model=model,
                                integration=integration,
                            )
                else:
                    raise Exception(f"Failed to update event: {await response.text()}")

    async def create(cls, records):
        result = await super().create(records)

        integration = await get_model("Integration").filter(identifier="integration_google_calendar").first()

        if not integration or not integration.enabled:
            return result

        user = env_ctx.get().user
        if not user:
            raise UserError("No user record found for the current request")

        access_token = user.google_access_token
        if access_token:
            is_valid = await get_model("Meeting").is_token_valid(access_token)
            if not is_valid:
                if not user.google_refresh_token:
                    return result

                client_id = integration.google_client_id
                client_secret = integration.google_client_secret
                token_data = await get_model("Meeting").refresh_google_token(
                    user.google_refresh_token, client_id, client_secret
                )
                if token_data and "access_token" in token_data:
                    access_token = token_data["access_token"]
                    user.google_access_token = access_token
                    await user.update(google_access_token=access_token)

        for instance in result:
            if instance._ctx.get("from_google", False):
                continue

            await instance.fetch_related("attendees")
            attendees = [{"name": a.name, "email": a.email} for a in instance.attendees]

            instance.start_time = instance.start_time.replace(microsecond=0, tzinfo=timezone.utc)
            instance.end_time = instance.end_time.replace(microsecond=0, tzinfo=timezone.utc)

            event_data = {
                "summary": instance.name,
                "description": instance.description,
                "start": {"dateTime": instance.start_time.isoformat()},
                "end": {"dateTime": instance.end_time.isoformat()},
                "attendees": attendees,
            }

            await instance.create_google_event(
                user.id, (user.google_calendar_id or "primary"), event_data, True, integration.id, "Meeting"
            )

        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)

        integration = await get_model("Integration").filter(identifier="integration_google_calendar").first()

        if not integration or not integration.enabled:
            return result

        user = env_ctx.get().user
        if not user:
            raise UserError("No user record found for the current request")

        for record in records:
            if record._ctx.get("from_google", False):
                continue

            with elevate():
                mapping = (
                    await get_model("IntegrationMapper")
                    .filter(
                        integration=integration,
                        local_id=str(record.id),
                    )
                    .first()
                )

            await record.fetch_related("attendees")
            attendees = [{"name": a.name, "email": a.email} for a in record.attendees]

            record.start_time = record.start_time.replace(microsecond=0, tzinfo=timezone.utc)
            record.end_time = record.end_time.replace(microsecond=0, tzinfo=timezone.utc)

            event_data = {
                "summary": record.name,
                "description": record.description,
                "start": {"dateTime": record.start_time.isoformat()},
                "end": {"dateTime": record.end_time.isoformat()},
                "attendees": attendees,
            }

            if mapping:
                await record.update_google_event(
                    user.id,
                    (user.google_calendar_id or "primary"),
                    mapping.remote_id,
                    event_data,
                    False,
                    integration.id,
                    "Meeting",
                )
            else:
                await record.create_google_event(
                    user.id, (user.google_calendar_id or "primary"), event_data, True, integration.id, "Meeting"
                )

        return result

    async def delete(cls, records):
        """Delete meetings and sync deletion to Google Calendar."""
        env = env_ctx.get()

        # Collect mappings before deletion for Google sync
        google_sync_data = []

        integration = await get_model("Integration").filter(identifier="integration_google_calendar").first()

        if integration and integration.enabled:
            for record in records:
                # Skip if this deletion came from Google sync
                if record._ctx and record._ctx.get("from_google", False):
                    continue

                with elevate():
                    mapping = (
                        await get_model("IntegrationMapper")
                        .filter(
                            integration=integration,
                            local_id=str(record.id),
                        )
                        .first()
                    )

                if mapping:
                    google_sync_data.append(
                        {
                            "remote_id": mapping.remote_id,
                            "integration_id": integration.id,
                        }
                    )

        # Perform deletion
        result = await super().delete(records)

        # Sync deletions to Google Calendar
        user = env.user
        if google_sync_data and user:
            for data in google_sync_data:
                await cls.delete_google_event(
                    user.id,
                    (user.google_calendar_id or "primary"),
                    data["remote_id"],
                    data["integration_id"],
                )

        return result

    async def sync_google_calendar(cls, user=None, auth_redirect=True, sync_from_date=None):
        integration = await get_model("Integration").filter(identifier="integration_google_calendar").first()

        if not integration or not integration.enabled:
            return True

        env = env_ctx.get()
        if user is None:
            user = await get_model("User").filter(id=env.user_id).first()
        if not user:
            raise UserError("No user record found for the current request")

        access_token = user.google_access_token
        refresh_token = user.google_refresh_token

        # Check if access token is valid or refresh if needed

        sync_started_at = datetime.now(timezone.utc)
        if sync_from_date is None:
            sync_from_date = integration.last_synced_date or sync_started_at

        client_id = integration.google_client_id
        client_secret = integration.google_client_secret  # Assume this exists in the Integration model

        if access_token and await get_model("Meeting").is_token_valid(access_token):
            # Sync events if token is valid
            async with aiohttp.ClientSession() as session:
                calendar_url = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
                headers = {"Authorization": f"Bearer {access_token}"}
                params = {
                    "timeMin": sync_from_date.isoformat(),
                    "singleEvents": "true",
                    "orderBy": "startTime",
                    "showDeleted": "true",  # Include deleted events
                }

                async with session.get(calendar_url, headers=headers, params=params) as response:
                    if response.status == 200:
                        events = await response.json()
                        # Filtered Events
                        filtered_events = [
                            {
                                "calendar_id": event.get("id"),
                                "deleted": event.get("status") == "cancelled",
                                "name": event.get("summary", "No Title"),
                                "meeting_link": event.get("hangoutLink"),
                                "start_time": event["start"].get("dateTime") or f"{event['start']['date']}T00:00:00Z",
                                "end_time": event["end"].get("dateTime") or f"{event['end']['date']}T00:00:00Z",
                                "description": event.get("description", "No Description"),
                                "event_attendees": [
                                    {
                                        "name": attendee.get("displayName", "No Name"),
                                        "email": attendee.get("email", "No Email"),
                                    }
                                    for attendee in event.get("attendees", [])
                                ],
                            }
                            for event in events.get("items", [])
                            if "start" in event
                            and (
                                (
                                    "dateTime" in event["start"]
                                    and datetime.fromisoformat(event["start"]["dateTime"])
                                    >= sync_from_date.replace(hour=0, minute=0, second=0, microsecond=0)
                                )
                                or (
                                    "date" in event["start"]
                                    and datetime.fromisoformat(event["start"]["date"]).date() >= sync_from_date.date()
                                )
                            )
                        ]

                        existing_mappping_ids = []

                        with elevate():
                            existing_mappings = (
                                await get_model("IntegrationMapper").filter(integration=integration).all()
                            )
                            if existing_mappings:
                                existing_mappping_ids = [mapping.remote_id for mapping in existing_mappings]

                        for event in filtered_events:
                            event_attendees = event["event_attendees"]
                            if event["calendar_id"] in existing_mappping_ids:
                                mappings = []
                                with elevate():
                                    mappings = (
                                        await get_model("IntegrationMapper")
                                        .filter(
                                            integration=integration,
                                            remote_id=event["calendar_id"],
                                        )
                                        .all()
                                    )

                                    if event["deleted"]:
                                        for mapping in mappings:
                                            await get_model("Meeting").filter(id=int(mapping.local_id)).delete()
                                            await mapping.delete(ctx={"from_google": True})
                                    else:
                                        for mapping in mappings:
                                            attendees = await get_model("Meeting").resolve_attendees(event_attendees)
                                            event["attendees"] = [["R", attendees]]
                                            meeting_event = (
                                                await get_model("Meeting").filter(id=int(mapping.local_id)).first()
                                            )
                                            if meeting_event:
                                                await meeting_event.update(
                                                    ctx={"from_google": True},
                                                    **event,
                                                )

                                continue

                            if event["deleted"]:
                                continue

                            attendees = await get_model("Meeting").resolve_attendees(event_attendees)

                            if attendees:
                                event["attendees"] = [["R", attendees]]

                            meeting_event = await get_model("Meeting").create(ctx={"from_google": True}, **event)

                            if meeting_event:
                                with elevate():
                                    mapping = {
                                        "local_id": str(meeting_event.id),
                                        "remote_id": event["calendar_id"],
                                        "integration": integration.id,
                                        "model": "Meeting",
                                    }

                                    await get_model("IntegrationMapper").create(**mapping)

                        # Advance the sync cursor so the next run only pulls
                        # events from this point forward.
                        with elevate():
                            await integration.update(last_synced_date=sync_started_at)

                    else:
                        logger.error(
                            "Failed to fetch events from Google Calendar:",
                            await response.text(),
                        )

        elif refresh_token:
            # Refresh token if access token is invalid or expired
            token_data = await get_model("Meeting").refresh_google_token(refresh_token, client_id, client_secret)
            if token_data and "access_token" in token_data:
                new_access_token = token_data["access_token"]
                user.google_access_token = new_access_token
                await user.save()  # Save the updated access token in the database
                return await cls.sync_google_calendar(auth_redirect=False)  # Retry the sync with the new token

        elif auth_redirect:
            # If no valid tokens, redirect to Google OAuth
            redirect_url = await get_param("base_url")
            redirect_uri = f"{redirect_url}/google_auth"
            scope = "https://www.googleapis.com/auth/calendar"
            state = f"{get_request_ctx('current_url')}&user_id={env_ctx.get().user_id}"
            encoded_state = urllib.parse.quote(state)
            auth_url = (
                "https://accounts.google.com/o/oauth2/v2/auth"
                f"?client_id={client_id}"
                f"&redirect_uri={redirect_uri}"  # Do not URL-encode
                f"&response_type=code"
                f"&scope={urllib.parse.quote(scope)}"
                f"&access_type=offline"
                f"&state={encoded_state}"
            )

            return {
                "type": "url",
                "url": auth_url,
            }
