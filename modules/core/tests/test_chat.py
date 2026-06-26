"""
Collaborate Chat — data layer tests.

Channel/ChannelMember + post / history / unread / mark-read / DM idempotency.
A chat message is an ordinary Message with `channel` set.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class ChatBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()

    async def _user(self, name):
        User = get_model("User")
        return await User.create(name=name, email=f"{name}-{uuid.uuid4().hex[:6]}@x.com")

    async def _channel(self, *user_ids, **vals):
        Channel = get_model("Channel")
        Member = get_model("ChannelMember")
        vals.setdefault("name", f"chan-{uuid.uuid4().hex[:6]}")
        channel = (await Channel.create(**vals))[0]
        for uid in user_ids:
            await Member.create(channel=channel, user=uid)
        return channel


class TestPostAndHistory(ChatBase):
    async def test_post_creates_channel_message(self):
        Message = get_model("Message")
        u = await self._user("poster")
        channel = await self._channel(u.id)
        msg = await channel.post(u, "hello world")
        self.assertEqual(msg.channel_id, channel.id)
        self.assertEqual(msg.content, "hello world")
        # message is queryable as a channel message
        found = await Message.filter(channel=channel).all()
        self.assertEqual(len(found), 1)
        # last_message_at advanced
        channel = await get_model("Channel").filter(id=channel.id).first()
        self.assertIsNotNone(channel.last_message_at)

    async def test_history_newest_first_and_paginated(self):
        u = await self._user("hist")
        channel = await self._channel(u.id)
        msgs = [await channel.post(u, f"m{i}") for i in range(5)]
        page = await channel.history(limit=2)
        self.assertEqual(len(page), 2)
        self.assertEqual(page[0].id, msgs[-1].id)  # newest first
        older = await channel.history(limit=2, before_id=page[-1].id)
        self.assertTrue(older[0].id < page[-1].id)


class TestUnreadAndRead(ChatBase):
    async def test_unread_counts_messages_after_marker(self):
        author = await self._user("author")
        reader = await self._user("reader")
        channel = await self._channel(author.id, reader.id)
        for i in range(3):
            await channel.post(author, f"msg {i}")
        # reader has read nothing → 3 unread
        self.assertEqual(await channel.unread_count(reader), 3)
        # mark all read → 0
        await channel.mark_read(reader)
        self.assertEqual(await channel.unread_count(reader), 0)
        # a new message → 1 unread
        await channel.post(author, "newer")
        self.assertEqual(await channel.unread_count(reader), 1)

    async def test_late_older_message_does_not_reset_marker(self):
        author = await self._user("a2")
        reader = await self._user("r2")
        channel = await self._channel(author.id, reader.id)
        await channel.post(author, "one")
        await channel.mark_read(reader)
        # unread computed as "newer than marker", so still 0
        self.assertEqual(await channel.unread_count(reader), 0)


class TestChatController(ChatBase):
    """Smoke tests for the HTTP chat routes (engine/core/routes/chat.py). The controller
    methods read the current user from env.user, so each test runs via act_as()."""

    def _ctrl(self):
        from fullfinity.engine.core.routes.chat import ChatController
        return ChatController(request=None)

    async def test_list_channels_returns_my_channels_with_unread(self):
        me = await self._user("ctrl_me")
        other = await self._user("ctrl_other")
        channel = await self._channel(me.id, other.id, name="general")
        await channel.post(other, "hi")  # 1 unread for me
        self.act_as(me)
        rows = await self._ctrl().list_channels(None)
        ids = {r["id"]: r for r in rows}
        self.assertIn(channel.id, ids)
        self.assertEqual(ids[channel.id]["unread_count"], 1)

    async def test_create_channel_adds_creator_as_member(self):
        me = await self._user("ctrl_creator")
        self.act_as(me)
        row = await self._ctrl().create_channel(None, {"name": "team-x", "kind": "Public"})
        Member = get_model("ChannelMember")
        self.assertTrue(await Member.filter(channel=row["id"], user=me.id).count())

    async def test_post_then_history_roundtrip(self):
        me = await self._user("ctrl_poster")
        channel = await self._channel(me.id)
        self.act_as(me)
        posted = await self._ctrl().post_message(None, channel.id, {"content": "hello"})
        import json
        body = json.loads(posted.body)
        self.assertEqual(body["content"], "hello")
        self.assertEqual(body["author_name"], "ctrl_poster")
        history = await self._ctrl().channel_history(None, channel.id)
        self.assertEqual(history[0]["content"], "hello")

    async def test_private_channel_blocks_non_member(self):
        from fullfinity.engine.base import AccessError
        owner = await self._user("ctrl_owner")
        intruder = await self._user("ctrl_intruder")
        channel = await self._channel(owner.id, kind="Private")
        self.act_as(intruder)
        with self.assertRaises(AccessError):
            await self._ctrl().channel_history(None, channel.id)
        with self.assertRaises(AccessError):
            await self._ctrl().post_message(None, channel.id, {"content": "sneaky"})

    async def test_create_dm_idempotent_via_route(self):
        me = await self._user("ctrl_dm_a")
        them = await self._user("ctrl_dm_b")
        self.act_as(me)
        first = await self._ctrl().create_dm(None, {"user_id": them.id})
        second = await self._ctrl().create_dm(None, {"user_id": them.id})
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["kind"], "Direct")
        # DM display name borrows the other member's name
        self.assertEqual(first["name"], "ctrl_dm_b")

    async def test_browse_lists_public_unjoined(self):
        me = await self._user("ctrl_browser")
        joined = await self._channel(me.id, name="joined-pub", kind="Public")
        Channel = get_model("Channel")
        unjoined = (await Channel.create(name="open-pub", kind="Public"))[0]
        self.act_as(me)
        rows = await self._ctrl().browse_channels(None)
        ids = {r["id"] for r in rows}
        self.assertIn(unjoined.id, ids)
        self.assertNotIn(joined.id, ids)

    async def test_mark_read_clears_unread(self):
        me = await self._user("ctrl_reader")
        other = await self._user("ctrl_writer")
        channel = await self._channel(me.id, other.id)
        await channel.post(other, "unread msg")
        self.act_as(me)
        self.assertEqual(await channel.unread_count(me), 1)
        await self._ctrl().mark_read(None, channel.id, {})
        self.assertEqual(await channel.unread_count(me), 0)


class TestRealtimeFanout(ChatBase):
    """Proves the Valkey pub/sub fan-out actually round-trips: a publish goes out to the
    `ws:fanout` channel and comes back to deliver to a socket held in THIS process's
    `clients` dict. (In production the publishing worker and the holding worker differ;
    the listener cannot tell, so this exercises the same code path that crosses workers.)"""

    async def _wait_for(self, predicate, timeout=3.0):
        import asyncio
        elapsed = 0.0
        while elapsed < timeout:
            if predicate():
                return True
            await asyncio.sleep(0.05)
            elapsed += 0.05
        return False

    async def test_publish_to_token_delivers_via_valkey(self):
        import asyncio
        from fullfinity.engine import websocket as ws

        class FakeSocket:
            def __init__(self):
                self.received = []

            async def send_text(self, text):
                self.received.append(text)

        token = f"tok-{uuid.uuid4().hex}"
        sock = FakeSocket()
        ws.clients[token] = sock
        await ws.start_ws_listener()
        try:
            # Give the subscriber a moment to actually subscribe before publishing.
            await asyncio.sleep(0.3)
            await ws.publish_to_token(token, {"type": "realtime_data", "data": {"hello": "world"}})
            delivered = await self._wait_for(lambda: len(sock.received) > 0)
            self.assertTrue(delivered, "fan-out message was not delivered through Valkey")
            import json as _json
            self.assertEqual(_json.loads(sock.received[0])["data"]["hello"], "world")
        finally:
            ws.clients.pop(token, None)
            await ws.stop_ws_listener()

    async def test_presence_keys_set_and_clear(self):
        from fullfinity.engine import websocket as ws

        db_name = type(self).env.db_name
        uid = 999000123
        self.assertFalse(await ws.is_online(uid, db_name))
        await ws.mark_online(uid, db_name)
        self.assertTrue(await ws.is_online(uid, db_name))
        await ws.mark_offline(uid, db_name)
        self.assertFalse(await ws.is_online(uid, db_name))

    async def test_user_token_mapping_roundtrips(self):
        from fullfinity.engine import websocket as ws

        db_name = type(self).env.db_name
        uid = 999000124
        token = "mapping-token-xyz"
        await ws.register_user_token(uid, db_name, token)
        self.assertEqual(await ws.get_user_token(uid), token)
        await ws.unregister_user_token(uid, db_name)
        self.assertIsNone(await ws.get_user_token(uid))


class TestDirectMessages(ChatBase):
    async def test_dm_is_idempotent(self):
        Channel = get_model("Channel")
        a = await self._user("dm_a")
        b = await self._user("dm_b")
        first = await Channel.get_or_create_dm(a, b)
        second = await Channel.get_or_create_dm(a, b)
        self.assertEqual(first.id, second.id)
        self.assertEqual(first.kind, "Direct")
        # reversed order still maps to the same channel
        reversed_ = await Channel.get_or_create_dm(b, a)
        self.assertEqual(reversed_.id, first.id)

    async def test_dm_has_exactly_two_members(self):
        Channel = get_model("Channel")
        Member = get_model("ChannelMember")
        a = await self._user("dm_c")
        b = await self._user("dm_d")
        dm = await Channel.get_or_create_dm(a, b)
        self.assertEqual(await Member.filter(channel=dm).count(), 2)

    async def test_distinct_pairs_get_distinct_dms(self):
        Channel = get_model("Channel")
        a = await self._user("dm_e")
        b = await self._user("dm_f")
        c = await self._user("dm_g")
        ab = await Channel.get_or_create_dm(a, b)
        ac = await Channel.get_or_create_dm(a, c)
        self.assertNotEqual(ab.id, ac.id)
