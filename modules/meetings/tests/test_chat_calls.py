# SPDX-License-Identifier: Apache-2.0
"""Video calls in chat are provided by Meetings — chat itself makes none.

Collaborate asks `Channel.calls_available` whether to offer "Start call" and
`Channel.start_call` to make one; this app answers. A call is a real meeting for right now
with the conversation's people, its link made on the configured video service, announced in
the conversation — and no invitation email, since everyone it is for is told there.
"""

import uuid
from unittest.mock import AsyncMock, patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestChatCalls(TestCase):
    async def setUp(self):
        self.queue = AsyncMock()
        self._patch = patch.object(get_model("Message"), "queue_email", new=self.queue)
        self._patch.start()

    async def tearDown(self):
        self._patch.stop()

    async def _user(self, name):
        return (await get_model("User").create(name=name, email=f"{uuid.uuid4().hex[:6]}@calls.example"))[0]

    async def _channel(self, *users, **vals):
        vals.setdefault("name", f"calls-{uuid.uuid4().hex[:6]}")
        channel = (await get_model("Channel").create(**vals))[0]
        await get_model("ChannelMember").create([{"channel": channel.id, "user": u.id} for u in users])
        return channel

    async def test_meetings_offers_calls(self):
        me = await self._user("Caller")
        self.assertTrue(await get_model("Channel").calls_available(me))

    async def test_a_call_is_a_meeting_now_announced_in_the_conversation(self):
        me = await self._user("Call Starter")
        them = await self._user("Call Joiner")
        channel = await self._channel(me, them)
        self.act_as(me)
        msg = await channel.start_call(me)

        meeting = await get_model("Meeting").filter(organizer=me.id).order_by("id DESC").prefetch_related("attendees").first()
        self.assertIsNotNone(meeting)
        self.assertTrue(meeting.video_call)
        self.assertTrue(meeting.meeting_link.startswith("http"))
        await me.fetch_related("contact")
        await them.fetch_related("contact")
        self.assertEqual({c.id for c in meeting.attendees}, {me.contact.id, them.contact.id})

        self.assertEqual(msg.channel_id, channel.id)
        self.assertIn('data-call-join=""', msg.content)
        self.assertIn(meeting.meeting_link, msg.content)
        self.assertEqual(self.queue.await_count, 0, "a call sends no invitation email")

    async def test_a_direct_call_is_named_after_the_other_person(self):
        me = await self._user("Dm Caller")
        them = await self._user("Dm Callee")
        dm = await get_model("Channel").get_or_create_dm(me, them)
        self.act_as(me)
        await dm.start_call(me)
        meeting = await get_model("Meeting").filter(organizer=me.id).order_by("id DESC").first()
        self.assertEqual(meeting.name, "Call with Dm Callee")
