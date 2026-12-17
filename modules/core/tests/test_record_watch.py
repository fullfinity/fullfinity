# SPDX-License-Identifier: Apache-2.0
"""
Record-watch registry — who has a record open in a Form, and the "record_changed" ping.

A write to a watched record pings every viewer (over the WS) so their open Form can offer to
reload; the editing user's own sockets are excluded so they don't get toasted for their own save.
Exclusion is by user_id, so EVERY socket of the editor is skipped (multiple tabs, a reconnect) —
not just the one token a user->token map happens to hold. These tests exercise the registry +
the targeting logic directly (no live socket needed).
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import env_ctx
from fullfinity.engine import websocket as ws


class RecordWatchBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()

    async def setUp(self):
        await super().setUp()
        self.db = env_ctx.get().db_name
        self.model = "Contact"
        self.doc = f"rw-{uuid.uuid4().hex[:8]}"  # unique per test → no cross-test collisions
        self.tokenA = f"tokA-{uuid.uuid4().hex[:8]}"
        self.tokenB = f"tokB-{uuid.uuid4().hex[:8]}"
        self.userA = 101
        self.userB = 202
        # Capture publishes instead of hitting the fan-out.
        self._published = []
        self._orig_publish = ws.publish_to_tokens

        async def _capture(tokens, message):
            self._published.append((list(tokens), message))

        ws.publish_to_tokens = _capture

    async def tearDown(self):
        ws.publish_to_tokens = self._orig_publish
        await super().tearDown()

    async def _targets(self, exclude_user_id=None):
        self._published.clear()
        await ws.notify_record_changed(self.model, self.doc, exclude_user_id=exclude_user_id)
        return self._published[0][0] if self._published else []


class TestRecordWatch(RecordWatchBase):
    async def test_watch_makes_viewer_a_target(self):
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        targets = await self._targets()
        self.assertIn(self.tokenA, targets)

    async def test_two_viewers_both_targeted(self):
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        await ws.watch_record(self.tokenB, self.db, self.model, self.doc, self.userB)
        targets = await self._targets()
        self.assertEqual({self.tokenA, self.tokenB}, set(targets))

    async def test_editor_excluded_by_user(self):
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        await ws.watch_record(self.tokenB, self.db, self.model, self.doc, self.userB)
        targets = await self._targets(exclude_user_id=self.userA)
        # The editor (userA) is not pinged for their own write; the other viewer still is.
        self.assertEqual([self.tokenB], targets)

    async def test_editor_excluded_on_all_their_sockets(self):
        # The bug this fixes: the editing user has the record open in two tabs (two tokens, one
        # user). Excluding by user_id must drop BOTH, so neither tab self-toasts on their save.
        tokenA2 = f"tokA2-{uuid.uuid4().hex[:8]}"
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        await ws.watch_record(tokenA2, self.db, self.model, self.doc, self.userA)
        await ws.watch_record(self.tokenB, self.db, self.model, self.doc, self.userB)
        targets = await self._targets(exclude_user_id=self.userA)
        self.assertEqual([self.tokenB], targets)

    async def test_sole_user_excluded_means_no_publish(self):
        # Both of the editor's sockets excluded and nobody else watching → no frame at all.
        tokenA2 = f"tokA2-{uuid.uuid4().hex[:8]}"
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        await ws.watch_record(tokenA2, self.db, self.model, self.doc, self.userA)
        self._published.clear()
        await ws.notify_record_changed(self.model, self.doc, exclude_user_id=self.userA)
        self.assertEqual([], self._published)  # nobody left to tell → no frame at all

    async def test_unwatch_stops_targeting(self):
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        await ws.unwatch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        self.assertEqual([], await self._targets())

    async def test_no_watchers_is_a_noop(self):
        self.assertEqual([], await self._targets())

    async def test_batched_notify_pings_each_watched_doc(self):
        # One pipelined lookup covering several records: each watched doc gets its own frame.
        doc2 = f"rw-{uuid.uuid4().hex[:8]}"
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        await ws.watch_record(self.tokenB, self.db, self.model, doc2, self.userB)
        self._published.clear()
        await ws.notify_records_changed(self.model, [self.doc, doc2], exclude_user_id=None)
        by_doc = {msg["data"]["document"]: set(tokens) for tokens, msg in self._published}
        self.assertEqual(by_doc.get(self.doc), {self.tokenA})
        self.assertEqual(by_doc.get(doc2), {self.tokenB})

    async def test_gate_reflects_watcher_presence(self):
        # The per-db gate is False with nobody watching, and watch_record lights it up (and
        # clears this worker's cached "no" so the next write here pings immediately).
        aws = await ws._get_aws()
        await aws.delete(ws._watchers_active_key(self.db))
        ws._watch_gate.pop(self.db, None)
        self.assertFalse(await ws._db_has_watchers(self.db))
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        self.assertTrue(await ws._db_has_watchers(self.db))

    async def test_clear_watches_drops_every_record(self):
        doc2 = f"rw-{uuid.uuid4().hex[:8]}"
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        await ws.watch_record(self.tokenA, self.db, self.model, doc2, self.userA)
        await ws.clear_watches(self.tokenA, self.db, self.userA)
        self.assertEqual([], await self._targets())
        self._published.clear()
        await ws.notify_record_changed(self.model, doc2, exclude_user_id=None)
        self.assertEqual([], self._published)

    async def test_legacy_bare_token_member_never_wrongly_excluded(self):
        # A pre-upgrade member is a bare token (no "<user_id>:" prefix). It has no recorded
        # user_id, so it must still be pinged (never silently excluded) on any write.
        aws = await ws._get_aws()
        await aws.sadd(ws._watch_key(self.db, self.model, self.doc), self.tokenA)  # bare, legacy
        targets = await self._targets(exclude_user_id=self.userA)
        self.assertEqual([self.tokenA], targets)


class TestRecordRelatedPush(RecordWatchBase):
    """A record's related collections — followers, activities, attachments — refresh themselves.

    They are separate rows, so a change to them is invisible to the record query and every
    open client keeps showing what it read on open. These pushes name the collection that
    went stale. They are SILENT by design: unlike a follower
    notification, nobody is being told anything, so there is no toast, bell or inbox row.
    """

    async def _push(self, part):
        """Push, then COMMIT — the frame is only ever sent once the write is visible."""
        self._published.clear()
        await ws.notify_record_related(self.model, self.doc, part)
        await env_ctx.get().run_after_commit_hooks()
        return self._published

    async def test_nothing_is_sent_before_the_write_commits(self):
        """The frame makes every viewer re-read the list at once, in its OWN transaction —
        which cannot see rows this one has not committed. Sent inline, that re-read raced
        the commit and came back with the old list: an activity scheduled from a record's
        panel did not appear until the page was reloaded."""
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        self._published.clear()

        await ws.notify_record_related(self.model, self.doc, "activities")
        self.assertEqual([], self._published, "published before the transaction committed")

        await env_ctx.get().run_after_commit_hooks()
        self.assertEqual(1, len(self._published))

    async def test_every_viewer_is_told_which_part_changed(self):
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        await ws.watch_record(self.tokenB, self.db, self.model, self.doc, self.userB)

        published = await self._push("followers")

        self.assertEqual(len(published), 1)
        tokens, message = published[0]
        self.assertEqual(sorted(tokens), sorted([self.tokenA, self.tokenB]))
        self.assertEqual(message["data"]["kind"], "record_related")
        self.assertEqual(message["data"]["part"], "followers")
        self.assertEqual(message["data"]["model"], self.model)

    async def test_nobody_watching_sends_nothing(self):
        """Refreshing a collection for a record nobody has open is pure waste."""
        self.assertEqual([], await self._push("activities"))

    async def test_the_author_is_not_excluded(self):
        """Unlike `record_changed` — which asks the OTHER person whether to reload — this
        is a stale list catching up, and the person who acted needs it as much as anyone."""
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        tokens, _ = (await self._push("activities"))[0]
        self.assertIn(self.tokenA, tokens)

    async def test_an_unknown_part_is_a_programming_error(self):
        """The client dispatches on `part`; an unrecognised one would silently do nothing,
        so it is refused at the source rather than shipped as a dead frame."""
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        with self.assertRaises(ValueError):
            await ws.notify_record_related(self.model, self.doc, "widgets")

    async def test_the_socket_token_is_addressed_not_the_registry_member(self):
        """A member is "<user_id>:<token>". Publishing the raw member addresses a token no
        socket holds — it fails silently and is indistinguishable from nobody watching,
        which is how live-append stopped working without anyone noticing."""
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)

        tokens, _ = (await self._push("files"))[0]

        self.assertEqual([self.tokenA], tokens)
        self.assertNotIn(f"{self.userA}:{self.tokenA}", tokens)

    async def test_a_new_message_reaches_viewers_too(self):
        """The same parsing bug lived in the message push; both read the registry now."""
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc, self.userA)
        self._published.clear()

        await ws.notify_record_message(self.model, self.doc, 4242)

        tokens, message = self._published[0]
        self.assertEqual([self.tokenA], tokens)
        self.assertEqual(message["data"]["kind"], "record_message")
        self.assertEqual(message["data"]["message_id"], 4242)


class TestLiveUpdatesNeedNoCaller(RecordWatchBase):
    """The pushes come from the WRITES, so no module has to remember them.

    Every one of these used to depend on the calling code opting in, which meant every
    module that forgot left an open screen showing stale data. These assert the framework
    raises them on its own — a module writing a message, an attachment or a follower any
    way it likes gets the live update for free.
    """

    async def setUp(self):
        await super().setUp()
        await self.ensure_admin_user()
        self.contact = await get_model("Contact").create(name=f"Live {uuid.uuid4().hex[:6]}")
        # Watch the real record these writes will land on.
        await ws.watch_record(self.tokenA, self.db, "Contact", self.contact.id, self.userA)
        self._published.clear()

    def _frames(self, kind):
        return [m for _tokens, m in self._published if m.get("data", {}).get("kind") == kind]

    async def _related_parts_after_commit(self):
        """A related-collection refresh is sent only once the write commits — a viewer's
        re-read cannot see uncommitted rows (see test_nothing_is_sent_before_the_write_commits)."""
        self.assertEqual([], self._frames("record_related"), "sent before the write committed")
        await env_ctx.get().run_after_commit_hooks()
        return [m["data"]["part"] for m in self._frames("record_related")]

    async def test_a_bare_message_create_reaches_viewers(self):
        """Not just `create_message` — the portal and live chat build messages directly."""
        await get_model("Message").create(
            content="posted directly", message_type="Note",
            model="Contact", document=self.contact.id,
        )
        self.assertTrue(self._frames("record_message"), "a message must live-append on its own")

    async def test_a_message_with_no_record_pushes_nothing(self):
        """A channel message belongs to no record — there is nothing to refresh."""
        await get_model("Message").create(content="channel conversation", message_type="Message")
        self.assertEqual([], self._frames("record_message"))

    async def test_attaching_a_file_refreshes_the_file_list(self):
        import base64

        await get_model("Attachment").create_from_file(
            base64.b64encode(b"a document"), "doc.pdf", model="Contact", record=self.contact.id,
        )
        parts = await self._related_parts_after_commit()
        self.assertIn("files", parts)

    async def test_following_refreshes_the_follower_list(self):
        """`followers` is a join table — the record itself is untouched, so the ordinary
        record-changed ping says nothing about it."""
        await self.contact.update(followers=[["link", self.contact.id]])
        parts = await self._related_parts_after_commit()
        self.assertIn("followers", parts)

    async def test_scheduling_an_activity_refreshes_the_activity_list(self):
        activity_type = await get_model("ActivityType").filter().first()
        if not activity_type:
            self.skipTest("no seeded activity type")
        admin = await get_model("User").filter(active=True).order_by("id ASC").first()
        await get_model("Activity").create(
            name="Call them back", activity_type=activity_type.id, assigned_to=admin.id,
            model="Contact", record=self.contact.id,
        )
        parts = await self._related_parts_after_commit()
        self.assertIn("activities", parts)
