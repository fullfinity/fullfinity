# SPDX-License-Identifier: Apache-2.0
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
    """Smoke tests for the HTTP chat routes (modules/core/routes/chat.py). The controller
    methods read the current user from env.user, so each test runs via act_as()."""

    def _ctrl(self):
        from fullfinity.modules.core.routes.chat import ChatController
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
        ws.attach_socket(token, sock)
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
            ws.detach_socket(token, sock)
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
        handle = await ws.register_user_token(uid, db_name, token)
        self.assertEqual(await ws.get_user_tokens(uid), [token])
        self.assertEqual(await ws.unregister_user_token(uid, db_name, handle), 0)
        self.assertEqual(await ws.get_user_tokens(uid), [])

    async def test_every_connection_of_a_user_is_reachable(self):
        """A laptop and a phone are two tokens; two tabs of one browser are one token
        twice. Every one of them is delivered to, and closing one leaves the rest."""
        from fullfinity.engine import websocket as ws

        db_name = type(self).env.db_name
        uid = 999000125
        laptop_tab1 = await ws.register_user_token(uid, db_name, "laptop")
        laptop_tab2 = await ws.register_user_token(uid, db_name, "laptop")
        phone = await ws.register_user_token(uid, db_name, "phone")
        try:
            self.assertEqual(sorted(await ws.get_user_tokens(uid)), ["laptop", "phone"])
            self.assertEqual(await ws.unregister_user_token(uid, db_name, laptop_tab1), 2)
            self.assertEqual(sorted(await ws.get_user_tokens(uid)), ["laptop", "phone"])
            self.assertEqual(await ws.unregister_user_token(uid, db_name, phone), 1)
            self.assertEqual(await ws.get_user_tokens(uid), ["laptop"])
        finally:
            await ws.unregister_user_token(uid, db_name, laptop_tab2)
            await ws.unregister_user_token(uid, db_name, phone)

    async def test_two_tabs_on_one_token_both_receive(self):
        """Closing one tab must not deafen its sibling."""
        from fullfinity.engine import websocket as ws

        class Sock:
            def __init__(self):
                self.received = []

            async def send_text(self, text):
                self.received.append(text)

        token = f"tok-{uuid.uuid4().hex}"
        first, second = Sock(), Sock()
        ws.attach_socket(token, first)
        ws.attach_socket(token, second)
        try:
            await ws._deliver_local({"tokens": [token], "message": {"n": 1}})
            self.assertEqual((len(first.received), len(second.received)), (1, 1))
            self.assertTrue(ws.detach_socket(token, first))
            await ws._deliver_local({"tokens": [token], "message": {"n": 2}})
            self.assertEqual((len(first.received), len(second.received)), (1, 2))
        finally:
            self.assertFalse(ws.detach_socket(token, second))


class TestEveryoneChannels(ChatBase):
    """`auto_join` channels hold every staff account regardless of which came first —
    a workspace seeds its channels before its first real login exists."""

    async def _everyone_channel(self, **vals):
        vals.setdefault("auto_join", True)
        return (await get_model("Channel").create(**vals))[0]

    async def test_new_user_joins_existing_everyone_channel(self):
        Member = get_model("ChannelMember")
        channel = await self._everyone_channel(name=f"all-{uuid.uuid4().hex[:6]}")
        later = await self._user("joined_after")
        self.assertTrue(await Member.filter(channel=channel.id, user=later.id).count())

    async def test_everyone_channel_picks_up_users_created_before_it(self):
        Member = get_model("ChannelMember")
        earlier = await self._user("joined_before")
        channel = await self._everyone_channel(name=f"all-{uuid.uuid4().hex[:6]}")
        self.assertTrue(await Member.filter(channel=channel.id, user=earlier.id).count())

    async def test_ordinary_channel_does_not_auto_join(self):
        Member = get_model("ChannelMember")
        channel = await self._everyone_channel(name=f"team-{uuid.uuid4().hex[:6]}", auto_join=False)
        outsider = await self._user("not_invited")
        self.assertFalse(await Member.filter(channel=channel.id, user=outsider.id).count())

    async def test_turning_everyone_on_brings_in_existing_staff(self):
        """Switching an ordinary channel to Everyone must add the people already here, not
        only the accounts created after it."""
        Member = get_model("ChannelMember")
        channel = await self._everyone_channel(name=f"team-{uuid.uuid4().hex[:6]}", auto_join=False)
        existing = await self._user("already_here")
        self.assertFalse(await Member.filter(channel=channel.id, user=existing.id).count())
        await channel.update(auto_join=True)
        self.assertTrue(await Member.filter(channel=channel.id, user=existing.id).count())

    async def test_portal_user_is_not_a_colleague(self):
        """A portal login is a customer — the company-wide channel is not theirs."""
        Member = get_model("ChannelMember")
        portal = await get_model("Group").filter(identifier="core_portal").first()
        channel = await self._everyone_channel(name=f"all-{uuid.uuid4().hex[:6]}")
        customer = await get_model("User").create(
            name="portal_customer",
            email=f"portal-{uuid.uuid4().hex[:6]}@x.com",
            groups=[["set", [portal.id]]],
        )
        self.assertFalse(await Member.filter(channel=channel.id, user=customer[0].id).count())

    async def test_membership_is_not_duplicated(self):
        """Re-syncing an everyone channel must not stack a second membership row."""
        Member = get_model("ChannelMember")
        user = await self._user("synced_twice")
        channel = await self._everyone_channel(name=f"all-{uuid.uuid4().hex[:6]}")
        await channel.sync_auto_join_members()
        self.assertEqual(await Member.filter(channel=channel.id, user=user.id).count(), 1)

    async def test_general_ships_with_the_product(self):
        """The channel a fresh workspace opens on — data/collaborate.yaml, not demo."""
        general = await get_model("Channel").filter(identifier="core_channel_general").first()
        self.assertIsNotNone(general, "core ships a `general` channel on every install")
        self.assertTrue(general.auto_join)
        member = await self._user("general_member")
        self.assertTrue(
            await get_model("ChannelMember").filter(channel=general.id, user=member.id).count()
        )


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


class EnforcedChatBase(ChatBase):
    """Runs a block as a given user with access control ENFORCED (the ambient test
    elevation off), so ownership and record rules are actually asked."""

    from contextlib import asynccontextmanager as _acm

    @_acm
    async def as_user(self, user):
        from fullfinity.engine.context import elevate_ctx

        await type(self).env.build_caches(only_user_registry=True)
        self.act_as(user)
        token = elevate_ctx.set(False)
        try:
            yield user
        finally:
            elevate_ctx.reset(token)

    def _ctrl(self):
        from fullfinity.modules.core.routes.chat import ChatController
        return ChatController(request=None)


class TestDirectMessagePairs(ChatBase):
    async def test_a_dm_with_yourself_is_your_own_notes(self):
        """Choosing yourself used to hand back your DM with somebody else."""
        Channel = get_model("Channel")
        Member = get_model("ChannelMember")
        me = await self._user("notes_me")
        other = await self._user("notes_other")
        with_other = await Channel.get_or_create_dm(me, other)
        notes = await Channel.get_or_create_dm(me, me)
        self.assertNotEqual(notes.id, with_other.id)
        self.assertEqual(await Member.filter(channel=notes.id).values_list("user", flat=True).all(), [me.id])
        self.assertEqual((await Channel.get_or_create_dm(me, me)).id, notes.id)

    async def test_the_database_holds_one_dm_per_pair(self):
        from fullfinity.engine.base import savepoint

        Channel = get_model("Channel")
        a = await self._user("pair_a")
        b = await self._user("pair_b")
        dm = await Channel.get_or_create_dm(b, a)
        self.assertEqual(dm.dm_key, f"{min(a.id, b.id)}:{max(a.id, b.id)}")
        with self.assertRaises(Exception):
            async with savepoint():
                await Channel.create(kind="Direct", dm_key=dm.dm_key)

    async def test_a_dm_is_only_with_a_colleague(self):
        from fullfinity.engine.base import UserError

        portal = await get_model("Group").filter(identifier="core_portal").first()
        customer = (await get_model("User").create(
            name="dm_customer", email=f"dmc-{uuid.uuid4().hex[:6]}@x.com", groups=[["set", [portal.id]]],
        ))[0]
        me = await self._user("dm_staff")
        with self.assertRaises(UserError):
            await get_model("Channel").get_or_create_dm(me, customer)

    async def test_existing_dms_are_keyed_by_the_upgrade(self):
        from fullfinity.modules.core.migrations import key_direct_messages_and_own_channels

        Channel, Member = get_model("Channel"), get_model("ChannelMember")
        a = await self._user("legacy_a")
        b = await self._user("legacy_b")
        oldest = (await Channel.create(kind="Direct"))[0]
        younger = (await Channel.create(kind="Direct"))[0]
        for ch in (oldest, younger):
            await Member.create([{"channel": ch.id, "user": a.id}, {"channel": ch.id, "user": b.id}])
        room = (await Channel.create(name=f"legacy-{uuid.uuid4().hex[:6]}", created_by=a.id, owner=None))[0]
        await room.update(owner=None)
        await key_direct_messages_and_own_channels(type(self).env)
        oldest = await Channel.filter(id=oldest.id).first()
        younger = await Channel.filter(id=younger.id).first()
        self.assertEqual(oldest.dm_key, f"{min(a.id, b.id)}:{max(a.id, b.id)}")
        self.assertFalse(younger.dm_key)
        self.assertEqual((await Channel.get_or_create_dm(a, b)).id, oldest.id)
        self.assertEqual((await Channel.filter(id=room.id).first()).owner_id, a.id)


class TestPostingAndThreads(ChatBase):
    async def test_posting_in_a_public_channel_needs_joining(self):
        """A non-member could read a public channel and its post half-failed on the
        channel write; now speaking in it means joining it first."""
        from fullfinity.engine.base import AccessError

        Channel = get_model("Channel")
        owner = await self._user("pub_owner")
        visitor = await self._user("pub_visitor")
        channel = await self._channel(owner.id, kind="Public")
        with self.assertRaises(AccessError):
            await channel.post(visitor, "hello")
        await get_model("ChannelMember").create(channel=channel.id, user=visitor.id)
        msg = await channel.post(visitor, "hello")
        self.assertEqual(msg.channel_id, channel.id)
        self.assertIsNotNone((await Channel.filter(id=channel.id).first()).last_message_at)

    async def test_replies_are_threads_not_timeline(self):
        a = await self._user("thr_a")
        b = await self._user("thr_b")
        channel = await self._channel(a.id, b.id)
        root = await channel.post(a, "question")
        reply = await channel.post(b, "answer", parent=root)
        nested = await channel.post(a, "thanks", parent=reply)
        self.assertEqual(nested.parent_id, root.id, "a reply to a reply joins the root's thread")
        self.assertEqual([m.id for m in await channel.history()], [root.id])
        self.assertEqual([m.id for m in await channel.thread(root)], [reply.id, nested.id])
        # b posted nothing top-level since a's question; a thread reply does not mark the
        # channel unread for anyone.
        self.assertEqual(await channel.unread_count(b), 1)
        await channel.mark_read(b)
        await channel.post(a, "more in thread", parent=root)
        self.assertEqual(await channel.unread_count(b), 0)

    async def test_a_reply_cannot_cross_conversations(self):
        from fullfinity.engine.base import UserError

        a = await self._user("cross_a")
        one = await self._channel(a.id)
        two = await self._channel(a.id)
        elsewhere = await one.post(a, "in one")
        with self.assertRaises(UserError):
            await two.post(a, "sneaky reply", parent=elsewhere)

    async def test_read_marker_only_moves_forward_within_its_channel(self):
        from fullfinity.engine.base import UserError

        a = await self._user("mark_a")
        b = await self._user("mark_b")
        channel = await self._channel(a.id, b.id)
        other = await self._channel(a.id, b.id)
        first = await channel.post(a, "one")
        await channel.post(a, "two")
        await channel.mark_read(b)
        await channel.mark_read(b, message=first)
        self.assertEqual(await channel.unread_count(b), 0, "an older id must not unread the newer message")
        foreign = await other.post(a, "elsewhere")
        with self.assertRaises(UserError):
            await channel.mark_read(b, message=foreign)

    async def test_posting_marks_your_own_message_read(self):
        a = await self._user("self_read")
        channel = await self._channel(a.id)
        await channel.post(a, "note to the room")
        self.assertEqual(await channel.unread_count(a), 0)

    async def test_a_mention_notifies_members_and_reading_clears_it(self):
        a = await self._user("men_a")
        b = await self._user("men_b")
        outsider = await self._user("men_out")
        channel = await self._channel(a.id, b.id)
        content = (
            f'<p>hey <span data-mention="" data-id="{b.id}">@men_b</span> and '
            f'<span data-mention="" data-id="{outsider.id}">@men_out</span></p>'
        )
        msg = await channel.post(a, content)
        await b.fetch_related("contact")
        await outsider.fetch_related("contact")
        Notified = get_model("FkMessageNotifiedContact")
        self.assertEqual(await Notified.filter(message=msg.id, contact=b.contact.id, read=False).count(), 1)
        self.assertEqual(await Notified.filter(message=msg.id, contact=outsider.contact.id).count(), 0,
                         "a mention of a non-member must not reveal the conversation")
        await channel.mark_read(b)
        self.assertEqual(await Notified.filter(message=msg.id, contact=b.contact.id, read=False).count(), 0)

    async def test_attachments_must_be_your_uploads_to_this_channel(self):
        import base64
        from fullfinity.engine.base import UserError

        Attachment = get_model("Attachment")
        a = await self._user("att_a")
        channel = await self._channel(a.id)
        other = await self._channel(a.id)
        data = base64.b64encode(b"hello").decode()
        self.act_as(a)
        mine = await Attachment.create_from_file(file_content=data, filename="a.txt", model="Channel", record=channel.id)
        elsewhere = await Attachment.create_from_file(file_content=data, filename="b.txt", model="Channel", record=other.id)
        msg = await channel.post(a, "", attachment_ids=[mine])
        self.assertEqual(await get_model("FkMessageAttachment").filter(message=msg.id).count(), 1)
        with self.assertRaises(UserError):
            await channel.post(a, "again", attachment_ids=[mine])
        with self.assertRaises(UserError):
            await channel.post(a, "foreign", attachment_ids=[elsewhere])


class TestChannelManagement(EnforcedChatBase):
    async def test_only_the_owner_removes_others_and_anyone_can_leave(self):
        from fullfinity.engine.base import AccessError

        Member = get_model("ChannelMember")
        owner = await self._user("mg_owner")
        member = await self._user("mg_member")
        third = await self._user("mg_third")
        channel = await self._channel(owner.id, member.id, third.id, created_by=owner.id, kind="Private")
        async with self.as_user(member):
            with self.assertRaises(AccessError):
                await self._ctrl().remove_member(None, channel.id, third.id)
        self.assertTrue(await Member.filter(channel=channel.id, user=third.id).count())
        async with self.as_user(owner):
            await self._ctrl().remove_member(None, channel.id, third.id)
        self.assertFalse(await Member.filter(channel=channel.id, user=third.id).count())
        async with self.as_user(member):
            await self._ctrl().leave_channel(None, channel.id)
        self.assertFalse(await Member.filter(channel=channel.id, user=member.id).count())

    async def test_ownership_passes_on_and_an_empty_private_channel_is_archived(self):
        Channel = get_model("Channel")
        owner = await self._user("pass_owner")
        heir = await self._user("pass_heir")
        channel = await self._channel(owner.id, heir.id, created_by=owner.id, kind="Private")
        await channel.leave(owner)
        channel = await Channel.filter(id=channel.id).first()
        self.assertEqual(channel.owner_id, heir.id)
        await channel.leave(heir)
        channel = await Channel.filter(id=channel.id).first()
        self.assertTrue(channel.is_archived)

    async def test_only_the_owner_archives(self):
        from fullfinity.engine.base import AccessError

        owner = await self._user("arch_owner")
        member = await self._user("arch_member")
        channel = await self._channel(owner.id, member.id, created_by=owner.id)
        async with self.as_user(member):
            renamed = await self._ctrl().update_channel(None, channel.id, {"name": "renamed"})
            self.assertEqual(renamed["name"], "renamed")
            with self.assertRaises(AccessError):
                await self._ctrl().update_channel(None, channel.id, {"archived": True})
        async with self.as_user(owner):
            row = await self._ctrl().update_channel(None, channel.id, {"archived": True})
        self.assertTrue(row["is_archived"])

    async def test_only_colleagues_can_be_added(self):
        from fullfinity.engine.base import UserError

        portal = await get_model("Group").filter(identifier="core_portal").first()
        customer = (await get_model("User").create(
            name="add_customer", email=f"addc-{uuid.uuid4().hex[:6]}@x.com", groups=[["set", [portal.id]]],
        ))[0]
        me = await self._user("add_me")
        channel = await self._channel(me.id, created_by=me.id)
        with self.assertRaises(UserError):
            await channel.add_members([customer.id])
        self.act_as(me)
        with self.assertRaises(UserError):
            await self._ctrl().create_channel(None, {"name": "with-customer", "member_ids": [customer.id]})


class TestMessageOwnership(EnforcedChatBase):
    async def test_only_the_author_edits_what_a_message_says(self):
        """The record rule let any colleague rewrite a public channel's messages, or a note
        on any record they could read, through the data API."""
        from fullfinity.engine.base import AccessError

        a = await self._user("own_a")
        b = await self._user("own_b")
        channel = await self._channel(a.id, b.id, kind="Public")
        msg = await channel.post(a, "original")
        async with self.as_user(b):
            mine_to_read = await get_model("Message").filter(id=msg.id).first()
            with self.assertRaises(AccessError):
                await mine_to_read.update(content="forged")
            with self.assertRaises(AccessError):
                await self._ctrl().edit_message(None, msg.id, {"content": "forged"})
        async with self.as_user(a):
            row = await self._ctrl().edit_message(None, msg.id, {"content": "corrected"})
        self.assertEqual(row["content"], "corrected")
        self.assertTrue(row["edited_at"])

    async def test_deleting_a_thread_start_keeps_the_replies(self):
        a = await self._user("del_a")
        b = await self._user("del_b")
        channel = await self._channel(a.id, b.id)
        root = await channel.post(a, "question")
        reply = await channel.post(b, "answer", parent=root)
        lone = await channel.post(a, "typo")
        Message = get_model("Message")
        async with self.as_user(a):
            await self._ctrl().delete_message(None, root.id)
            await self._ctrl().delete_message(None, lone.id)
        self.assertTrue((await Message.filter(id=root.id).first()).deleted_at)
        self.assertIsNotNone(await Message.filter(id=reply.id).first())
        self.assertIsNone(await Message.filter(id=lone.id).first())
        history = await self._ctrl().channel_history(None, channel.id)
        placeholder = next(m for m in history if m["id"] == root.id)
        self.assertTrue(placeholder["deleted"])
        self.assertEqual(placeholder["content"], "")
        self.assertEqual(placeholder["reply_count"], 1)

    async def test_reactions_toggle_and_are_counted(self):
        a = await self._user("rx_a")
        b = await self._user("rx_b")
        channel = await self._channel(a.id, b.id)
        msg = await channel.post(a, "ship it?")
        async with self.as_user(b):
            row = await self._ctrl().react(None, msg.id, {"emoji": "👍"})
        self.assertEqual([(r["emoji"], r["user_ids"]) for r in row["reactions"]], [("👍", [b.id])])
        async with self.as_user(a):
            row = await self._ctrl().react(None, msg.id, {"emoji": "👍"})
        self.assertEqual(sorted(row["reactions"][0]["user_ids"]), sorted([a.id, b.id]))
        async with self.as_user(b):
            row = await self._ctrl().react(None, msg.id, {"emoji": "👍"})
        self.assertEqual(row["reactions"][0]["user_ids"], [a.id])


class TestChatRoutesAtScale(EnforcedChatBase):
    async def test_channel_list_reports_unread_mentions_and_mute(self):
        a = await self._user("lst_a")
        b = await self._user("lst_b")
        chans = [await self._channel(a.id, b.id) for _ in range(3)]
        await chans[0].post(b, "one")
        await chans[0].post(b, "two")
        await chans[1].post(b, f'<span data-mention="" data-id="{a.id}">@lst_a</span>')
        member = await get_model("ChannelMember").filter(channel=chans[2].id, user=a.id).first()
        await member.update(is_muted=True)
        async with self.as_user(a):
            rows = {r["id"]: r for r in await self._ctrl().list_channels(None)}
        self.assertEqual(rows[chans[0].id]["unread_count"], 2)
        self.assertEqual(rows[chans[1].id]["mention_count"], 1)
        self.assertTrue(rows[chans[2].id]["muted"])
        self.assertEqual(rows[chans[0].id]["last_message"]["snippet"], "two")

    async def test_search_finds_my_conversations_and_public_ones_only(self):
        a = await self._user("srch_a")
        b = await self._user("srch_b")
        mine = await self._channel(a.id, b.id, kind="Private")
        public = await self._channel(b.id, kind="Public")
        hidden = await self._channel(b.id, kind="Private")
        word = f"zebra{uuid.uuid4().hex[:6]}"
        await mine.post(b, f"the {word} in mine")
        await public.post(b, f"the {word} in public")
        await hidden.post(b, f"the {word} hidden")
        async with self.as_user(a):
            rows = await self._ctrl().search(None, q=word)
        found = {r["channel_id"] for r in rows}
        self.assertEqual(found, {mine.id, public.id})

    async def test_search_matches_words_from_their_start(self):
        a = await self._user("srch_words")
        channel = await self._channel(a.id, kind="Private")
        word = f"zebra{uuid.uuid4().hex[:6]}"
        hit = await channel.post(a, f"<p>The {word} delivery truck</p>")
        await channel.post(a, f"<p>The {word} arrived</p>")
        async with self.as_user(a):
            rows = await self._ctrl().search(None, q=f"tru {word[:7]}")
        self.assertEqual([r["id"] for r in rows], [hit.id])
        self.assertEqual(rows[0]["kind"], "chat")

    async def test_search_finds_record_conversations_only_on_records_i_can_open(self):
        """A record's conversation is found by its words — but only on a record its reader
        may open. The Message rule admits every record of a readable model; a record rule can
        still hide one record, and a search result would otherwise quote it."""
        Contact = get_model("Contact")
        Message = get_model("Message")
        Group = get_model("Group")
        a = await self._user("srch_rec")
        word = f"walrus{uuid.uuid4().hex[:6]}"
        seen = (await Contact.create(name=f"Seen {word}"))[0]
        hidden = (await Contact.create(name=f"Hidden {word}"))[0]
        older = (await Message.create(model="Contact", document=seen.id, message_type="Note",
                                      content=f"<p>first {word} note</p>"))[0]
        newest = (await Message.create(model="Contact", document=seen.id, message_type="Message",
                                       content=f"<p>second {word} reply</p>"))[0]
        await Message.create(model="Contact", document=hidden.id, message_type="Note",
                             content=f"<p>secret {word} note</p>")
        internal = await Group.filter(identifier="core_internal").first()
        await get_model("RecordRule").create(
            name="search test: hide one contact", model="Contact",
            rule=f"Q(id__neq={hidden.id})", groups=[["link", [internal.id]]],
            read_perm=True, write_perm=True, create_perm=True, delete_perm=True,
        )
        async with self.as_user(a):
            rows = await self._ctrl().search(None, q=word)
        records = [r for r in rows if r["kind"] == "record"]
        # One row per RECORD — its newest matching message — and never the hidden one.
        self.assertEqual([(r["model"], r["document"]) for r in records], [("Contact", seen.id)])
        self.assertEqual(records[0]["id"], newest.id)
        self.assertNotEqual(records[0]["id"], older.id)
        self.assertEqual(records[0]["key"], f"Contact:{seen.id}")

    async def test_a_preview_of_an_unjoined_public_channel(self):
        from fullfinity.engine.base import AccessError

        a = await self._user("prev_a")
        b = await self._user("prev_b")
        public = await self._channel(b.id, kind="Public")
        private = await self._channel(b.id, kind="Private")
        async with self.as_user(a):
            row = await self._ctrl().get_channel(None, public.id)
            self.assertFalse(row["is_member"])
            with self.assertRaises(Exception):
                await self._ctrl().get_channel(None, private.id)


class TestRuleDoesNotMultiplyAggregates(EnforcedChatBase):
    async def test_a_to_many_read_rule_counts_each_row_once(self):
        """The Message read rule reaches through `channel__members`; as a join it repeated
        each message once per member, and a grouped Count came back multiplied — only for
        the users the rule applies to. It is asked as a semi-join for aggregates now."""
        from fullfinity.engine.Q import Count

        members = [await self._user(f"agg_{i}") for i in range(3)]
        # Public: the rule's `kind='Public'` branch admits every joined member row, which is
        # what multiplied the count (on a Private channel `members = me` keeps one row).
        channel = await self._channel(*[m.id for m in members], kind="Public")
        for i in range(2):
            await channel.post(members[0], f"m{i}")
        Message = get_model("Message")

        def grouped():
            return (
                Message.filter(channel=channel.id).order_by()
                .annotate(n=Count("id")).group_by("channel__id").all()
            )

        elevated = await grouped()
        async with self.as_user(members[1]):
            as_member = await grouped()
        self.assertEqual([int(r.get("n")) for r in elevated], [2])
        self.assertEqual([int(r.get("n")) for r in as_member], [2])


class TestCallAnnouncement(ChatBase):
    async def test_a_call_message_holds_only_its_link_marked_as_a_call(self):
        """Each reader's screen draws the card in their own language, so the stored message
        is just the link — escaped, so a link cannot become markup."""
        a = await self._user("call_a")
        channel = await self._channel(a.id)
        msg = await channel.announce_call(a, 'https://meet.example/room?x=1&y="2"')
        self.assertEqual(
            msg.content,
            '<p><a href="https://meet.example/room?x=1&amp;y=&quot;2&quot;" data-call-join="">'
            'https://meet.example/room?x=1&amp;y=&quot;2&quot;</a></p>',
        )
