"""
Record-watch registry — who has a record open in a Form, and the "record_changed" ping.

A write to a watched record pings every viewer (over the WS) so their open Form can offer to
reload; the editor's own session is excluded so they don't get toasted for their own save.
These tests exercise the registry + the targeting logic directly (no live socket needed).
"""

import uuid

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
        # Capture publishes instead of hitting the fan-out.
        self._published = []
        self._orig_publish = ws.publish_to_tokens

        async def _capture(tokens, message):
            self._published.append((list(tokens), message))

        ws.publish_to_tokens = _capture

    async def tearDown(self):
        ws.publish_to_tokens = self._orig_publish
        await super().tearDown()

    async def _targets(self, exclude_token=None):
        self._published.clear()
        await ws.notify_record_changed(self.model, self.doc, exclude_token=exclude_token)
        return self._published[0][0] if self._published else []


class TestRecordWatch(RecordWatchBase):
    async def test_watch_makes_viewer_a_target(self):
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc)
        targets = await self._targets()
        self.assertIn(self.tokenA, targets)

    async def test_two_viewers_both_targeted(self):
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc)
        await ws.watch_record(self.tokenB, self.db, self.model, self.doc)
        targets = await self._targets()
        self.assertEqual({self.tokenA, self.tokenB}, set(targets))

    async def test_editor_session_excluded(self):
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc)
        await ws.watch_record(self.tokenB, self.db, self.model, self.doc)
        targets = await self._targets(exclude_token=self.tokenA)
        # The editor (tokenA) is not pinged for their own write; the other viewer still is.
        self.assertEqual([self.tokenB], targets)

    async def test_sole_viewer_excluded_means_no_publish(self):
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc)
        self._published.clear()
        await ws.notify_record_changed(self.model, self.doc, exclude_token=self.tokenA)
        self.assertEqual([], self._published)  # nobody left to tell → no frame at all

    async def test_unwatch_stops_targeting(self):
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc)
        await ws.unwatch_record(self.tokenA, self.db, self.model, self.doc)
        self.assertEqual([], await self._targets())

    async def test_no_watchers_is_a_noop(self):
        self.assertEqual([], await self._targets())

    async def test_batched_notify_pings_each_watched_doc(self):
        # One pipelined lookup covering several records: each watched doc gets its own frame.
        doc2 = f"rw-{uuid.uuid4().hex[:8]}"
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc)
        await ws.watch_record(self.tokenB, self.db, self.model, doc2)
        self._published.clear()
        await ws.notify_records_changed(self.model, [self.doc, doc2], exclude_token=None)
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
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc)
        self.assertTrue(await ws._db_has_watchers(self.db))

    async def test_clear_watches_drops_every_record(self):
        doc2 = f"rw-{uuid.uuid4().hex[:8]}"
        await ws.watch_record(self.tokenA, self.db, self.model, self.doc)
        await ws.watch_record(self.tokenA, self.db, self.model, doc2)
        await ws.clear_watches(self.tokenA, self.db)
        self.assertEqual([], await self._targets())
        self._published.clear()
        await ws.notify_record_changed(self.model, doc2, exclude_token=None)
        self.assertEqual([], self._published)
