# SPDX-License-Identifier: Apache-2.0
"""Zoom as a video provider for meetings.

A meeting marked as a video call whose provider resolves to Zoom gets a Zoom meeting created
in its organizer's Zoom account, and that meeting's join link. From then on the Zoom meeting
follows it: a new time, title or agenda is sent to Zoom, and deleting the meeting deletes the
Zoom meeting. Zoom has no calendar to sync — the attendees' invitation comes from here — so
this is the whole of the integration's reach.
"""

import logging

from fullfinity.engine.base import *
from fullfinity.engine.utils import html_to_text

from ._zoom import (
    active_zoom_integration,
    api_error_message,
    is_meeting_gone,
    resolve_zoom_token,
    zoom_api,
)

logger = logging.getLogger(__name__)

_ZOOM = "Zoom"
# What a Zoom meeting shows of ours; a change to anything else is not sent.
_SYNC_FIELDS = frozenset({"name", "description", "start_time", "end_time", "all_day"})
# Zoom's limits on a scheduled meeting's fields.
_TOPIC_MAX = 200
_AGENDA_MAX = 2000
_DURATION_MAX_MIN = 1440


async def _token_for(user):
    """A Zoom token for `user` when Zoom is set up and they have connected — None otherwise.
    Elevated: the organizer's stored token is read (and refreshed) whoever is saving."""
    if not user or not await active_zoom_integration():
        return None
    with elevate():
        return await resolve_zoom_token(user)


async def _host_token(host_id):
    if not host_id:
        return None
    with elevate():
        host = await get_model("User").filter(id=host_id).first()
    return await _token_for(host)


async def _delete_zoom_meeting(zoom_meeting_id, host_id):
    """Delete a Zoom meeting. Never blocks: the meeting here is going (or getting a new
    link) whatever Zoom answers, so a failure is logged."""
    access_token = await _host_token(host_id)
    if not access_token:
        logger.warning("Zoom meeting %s was left in Zoom: its host is not connected", zoom_meeting_id)
        return
    status, data = await zoom_api("DELETE", f"/meetings/{zoom_meeting_id}", access_token)
    if status not in (200, 204) and not is_meeting_gone(status, data):
        logger.warning("Zoom meeting %s was not deleted: %s", zoom_meeting_id, api_error_message(status, data))


class ZoomUser(Model):
    """Per-user Zoom credentials. A Zoom connection authorizes one person's own account."""

    _verbose_name = "Zoom User"
    __inherit__ = "User"

    zoom_access_token = Encrypted(description="Zoom Access Token")
    zoom_refresh_token = Encrypted(description="Zoom Refresh Token")
    zoom_token_expiry = Datetime(description="Zoom Token Expiry")
    # The Zoom account the tokens belong to: Zoom's deauthorization notice names it, and it is
    # how that notice finds whose connection to forget.
    zoom_user_id = Char(max_length=64, description="Zoom User ID", index=True)


class ZoomConfiguration(Model):
    _verbose_name = "Zoom Configuration"
    __inherit__ = "Configuration"
    _selection_add = {"meeting_video_provider": [_ZOOM]}


class ZoomMeeting(Model):
    _verbose_name = "Zoom Meeting"
    __inherit__ = "Meeting"

    zoom_meeting_id = Char(max_length=32, readonly=True, description="Zoom Meeting ID")
    # Whose Zoom account holds the meeting. Kept apart from the organizer: the meeting can be
    # handed to a colleague, but the Zoom meeting stays in the account that created it, and
    # only that account's token may change or delete it.
    zoom_host = ManyToOne(
        "User", related_name="zoom_hosted_meetings", on_delete="SET NULL",
        readonly=True, description="Zoom Host",
    )

    # ---- video provider ------------------------------------------------------------------

    async def _automatic_video_provider(self):
        if await _token_for(await self._video_link_user()):
            return _ZOOM
        return await super()._automatic_video_provider()

    async def _create_video_link(self, provider):
        if provider != _ZOOM:
            return await super()._create_video_link(provider)
        if not await active_zoom_integration():
            raise UserError(t(
                "Zoom links need the Zoom integration, which is not set up. Set it up, or choose "
                "another video provider under Meetings → Setup."
            ))
        user = await self._video_link_user()
        access_token = await _token_for(user)
        if not access_token:
            raise UserError(t(
                "A Zoom link is created in the organizer's Zoom account, and {name} has not "
                "connected one. Connect it under My Profile, or set the video provider to "
                "Automatic under Meetings → Setup.",
                name=user.name if user else t("the organizer"),
            ))
        # A link cleared by hand is being replaced: the Zoom meeting behind the old one goes.
        if self.zoom_meeting_id:
            await _delete_zoom_meeting(self.zoom_meeting_id, self.zoom_host_id)
        status, data = await zoom_api("POST", "/users/me/meetings", access_token, json_body=self._zoom_body())
        if status not in (200, 201) or not data or not data.get("join_url"):
            raise UserError(t("Zoom did not create the meeting: {reason}", reason=api_error_message(status, data)))
        await self.with_ctx(meeting_skip_invitations=True).update(
            zoom_meeting_id=str(data["id"]), zoom_host=user.id,
        )
        return data["join_url"]

    def _zoom_body(self):
        """The scheduled-meeting fields Zoom keeps. Times are stored as naive UTC, which
        Zoom reads as UTC when they end in Z."""
        start = self._to_naive_utc(self.start_time)
        if self.all_day:
            minutes = _DURATION_MAX_MIN
        else:
            minutes = int((self._to_naive_utc(self.end_time) - start).total_seconds() // 60)
        return {
            "topic": (self.name or "")[:_TOPIC_MAX],
            "type": 2,  # a scheduled meeting
            "start_time": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "duration": max(1, min(_DURATION_MAX_MIN, minutes)),
            "agenda": html_to_text(self.description or "")[:_AGENDA_MAX],
        }

    # ---- keeping the Zoom meeting in step ------------------------------------------------

    async def _zoom_push_update(self):
        """Send this meeting's time, title and agenda to its Zoom meeting.

        Zoom only reschedules a meeting that has not started, so a past one is left alone. A
        host who has since disconnected Zoom cannot be acted for, which is logged rather than
        refused: the meeting here is still theirs to edit.
        """
        if self._to_naive_utc(self.start_time) <= utc_now():
            return
        access_token = await _host_token(self.zoom_host_id)
        if not access_token:
            logger.warning("Meeting %s: its Zoom host is not connected, so Zoom was not updated", self.id)
            return
        status, data = await zoom_api("PATCH", f"/meetings/{self.zoom_meeting_id}", access_token,
                                      json_body=self._zoom_body())
        if status in (200, 204):
            return
        if is_meeting_gone(status, data):
            raise UserError(t(
                "The Zoom meeting behind this meeting's link was deleted in Zoom. Clear the "
                "Meeting Link and save to create a new one."
            ))
        raise UserError(t("Zoom did not accept the change: {reason}", reason=api_error_message(status, data)))

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if set(vals) & _SYNC_FIELDS:
            for meeting in records:
                if meeting.zoom_meeting_id:
                    await meeting._zoom_push_update()
        return result

    async def delete(cls, records):
        hosted = [(m.zoom_meeting_id, m.zoom_host_id) for m in records if m.zoom_meeting_id]
        result = await super().delete(records)
        for zoom_meeting_id, host_id in hosted:
            await _delete_zoom_meeting(zoom_meeting_id, host_id)
        return result
