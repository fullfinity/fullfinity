# SPDX-License-Identifier: Apache-2.0
"""Video calls in chat, made by Meetings.

Collaborate makes no calls of its own and does not know this app exists: it asks
`Channel.calls_available` whether to offer "Start call", and `Channel.start_call` to make
one. Meetings answers both — a call is a meeting happening now, with the conversation's
people, on the video service chosen in Meetings settings (Jitsi, or a connected Zoom, Google
Meet or Teams). Uninstalling Meetings takes the answers away, and chat simply stops offering
calls; the call messages already posted keep their links.
"""

from datetime import timedelta

from fullfinity.engine.base import *


class ChannelMeetings(Model):
    __inherit__ = "Channel"

    async def calls_available(cls, user) -> bool:
        # A call is a meeting this user organizes, so it is theirs to start if they may
        # create meetings. Asked, not enforced: the create below still enforces it.
        if get_model("Meeting").probe_access("create"):
            return True
        return await super().calls_available(user)

    async def start_call(self, user):
        """A meeting for right now with this conversation's people, its video link made on
        the configured service, announced in the conversation.

        No invitation email goes out: everyone it is for is told in the conversation, and
        by notification if they are not looking. The meeting is still a real one — it is
        on the organizer's and the attendees' calendars, with its link."""
        Meeting = get_model("Meeting")
        member_ids = await get_model("ChannelMember").filter(channel=self.id).values_list("user", flat=True).all()
        with elevate():
            contact_ids = [
                c for c in await get_model("User").filter(id__in=list(member_ids)).values_list("contact", flat=True).all() if c
            ]
            peers = [
                n for n in await get_model("User").filter(id__in=[m for m in member_ids if m != user.id]).values_list("name", flat=True).all() if n
            ]
        if self.kind == "Direct":
            name = t("Call with {people}", people=summarize_list(peers)) if peers else t("Call")
        else:
            name = t("Call in #{channel}", channel=self.name or "")
        now = utc_now()
        meeting = (await Meeting.create(
            name=name,
            start_time=now,
            end_time=now + timedelta(hours=1),
            organizer=user.id,
            attendees=[["link", contact_ids]],
            ctx={"meeting_skip_invitations": True},
        ))[0]
        # The link is made here rather than by marking the meeting a video call on create:
        # that path tells the person saving a meeting form what its new link is, and here the
        # conversation is what says it.
        link = await meeting._create_video_link(await meeting._video_provider())
        await meeting.with_ctx(meeting_skip_invitations=True).update(video_call=True, meeting_link=link)
        return await self.announce_call(user, link)
