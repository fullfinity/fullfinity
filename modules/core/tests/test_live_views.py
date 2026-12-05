# SPDX-License-Identifier: Apache-2.0
"""
Live views — a view that declares `live` refreshes when the records it shows change.

Pins the server half (engine/live_views.py + the model-level watch in engine/websocket.py):

* every write a transaction makes is noted at the CONNECTION — ORM create/update/delete and
  raw SQL alike — so no write path can silently fail to refresh a screen;
* a written table becomes the model names it carries (a link table answers for both models
  it joins);
* a model watch is held per TAB, so one tab closing a view does not stop another's updates;
* everyone watching a changed model gets one frame naming it — the editor's tabs included.
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.env import Env
from fullfinity.engine.testing import TestCase
from fullfinity.engine import live_views
from fullfinity.engine import websocket as ws


class TestWrittenTables(TestCase):
    """The statement → tables reading. Over-matching is harmless (a non-table maps to no
    model); under-matching is a screen that stops updating, so the cases are writes."""

    def test_reads_are_not_writes(self):
        self.assertEqual(frozenset(), live_views.written_tables("SELECT * FROM transfer WHERE id = $1"))
        self.assertEqual(frozenset(), live_views.written_tables("SELECT updated_at, deleted FROM t"))

    def test_each_write_verb_names_its_table(self):
        cases = {
            'INSERT INTO "transfer" (a) VALUES ($1) RETURNING *': "transfer",
            'UPDATE "stockreservation" AS t SET "quantity" = d.v FROM (SELECT 1) d': "stockreservation",
            "DELETE FROM sale_order WHERE id = ANY($1::bigint[])": "sale_order",
            "TRUNCATE TABLE scratch": "scratch",
            'update public."Contact" set name = $1': "contact",
        }
        for query, table in cases.items():
            self.assertIn(table, live_views.written_tables(query), query)

    def test_a_write_inside_a_cte_counts(self):
        tables = live_views.written_tables("WITH moved AS (DELETE FROM a RETURNING *) INSERT INTO b SELECT * FROM moved")
        self.assertEqual({"a", "b"}, set(tables))


class TestWritesAreNotedAtTheConnection(TestCase):
    """The ORM writes through many paths; the connection sees every one of them."""

    async def setUp(self):
        await super().setUp()
        self.conn = env_ctx.get().conn
        await get_model("Contact").flush()
        self.conn.reset_written_tables()
        self.table = get_model("Contact")._table_name.lower()

    async def _written(self):
        await get_model("Contact").flush()
        return self.conn.take_written_tables()

    async def test_create_is_noted(self):
        await get_model("Contact").create(name=f"live-{uuid.uuid4().hex[:6]}")
        self.assertIn(self.table, await self._written())

    async def test_update_is_noted(self):
        contact = await get_model("Contact").create(name=f"live-{uuid.uuid4().hex[:6]}")
        await self._written()
        await contact.update(name="renamed")
        self.assertIn(self.table, await self._written())

    async def test_delete_is_noted(self):
        contact = await get_model("Contact").create(name=f"live-{uuid.uuid4().hex[:6]}")
        await self._written()
        await contact.delete()
        self.assertIn(self.table, await self._written())

    async def test_raw_sql_is_noted(self):
        """A module's own SQL refreshes screens too — nothing to remember to call."""
        await self.conn.execute(f'UPDATE "{self.table}" SET name = name WHERE id = -1')
        self.assertIn(self.table, self.conn.take_written_tables())

    async def test_taking_forgets(self):
        await self.conn.execute(f'UPDATE "{self.table}" SET name = name WHERE id = -1')
        self.conn.take_written_tables()
        self.assertEqual(frozenset(), self.conn.take_written_tables())


class TestTablesBecomeModels(TestCase):
    async def test_a_models_table_names_the_model(self):
        db = env_ctx.get().db_name
        table = get_model("Contact")._table_name.lower()
        self.assertIn("Contact", live_views.models_for_tables(db, {table}))

    async def test_a_name_that_is_no_table_names_nothing(self):
        db = env_ctx.get().db_name
        self.assertEqual(frozenset(), live_views.models_for_tables(db, {"skip", "set"}))

    async def test_a_link_table_answers_for_both_models_it_joins(self):
        """Tagging an order writes only the link table, yet a list of orders shows the tags."""
        db = env_ctx.get().db_name
        cache = Env._model_caches[db]
        through = next(
            (m for m in cache.values() if getattr(m, "_is_through_table", False) and getattr(m, "_through_fields", None)),
            None,
        )
        self.assertIsNotNone(through, "no many-to-many link model is installed")
        ends = {through._fields[fk].related_model.replace("fullfinity.", "") for fk in through._through_fields}
        models = live_views.models_for_tables(db, {through._table_name.lower()})
        self.assertTrue(ends <= models, f"{sorted(ends)} not all in {sorted(models)}")


class LiveWatchBase(TestCase):
    async def setUp(self):
        await super().setUp()
        self.db = env_ctx.get().db_name
        self.model = f"LiveModel{uuid.uuid4().hex[:6]}"  # unique → no cross-test collisions
        self.token = f"tok-{uuid.uuid4().hex[:8]}"
        self.other = f"tok-{uuid.uuid4().hex[:8]}"
        self._published = []
        self._orig_publish = ws.publish_to_tokens

        async def _capture(tokens, message):
            self._published.append((sorted(tokens), message))

        ws.publish_to_tokens = _capture

    async def tearDown(self):
        ws.publish_to_tokens = self._orig_publish
        await ws.clear_watches(self.token, self.db, 1)
        await ws.clear_watches(self.other, self.db, 2)
        await super().tearDown()

    async def _watch(self, token, user, socket, model=None):
        await ws.watch_record(token, self.db, model or self.model, ws.MODEL_WATCH, user, socket)

    async def _notify(self, *models):
        self._published.clear()
        await ws.notify_models_changed(self.db, models or (self.model,))
        return self._published


class TestModelWatch(LiveWatchBase):
    async def test_a_watcher_is_told_the_model_changed(self):
        await self._watch(self.token, 1, "tabA")
        self.assertEqual([([self.token], {"type": "live_changed", "models": [self.model]})], await self._notify())

    async def test_nobody_watching_sends_nothing(self):
        self.assertEqual([], await self._notify())

    async def test_the_frame_names_only_the_models_a_session_watches(self):
        unwatched = f"Other{uuid.uuid4().hex[:6]}"
        await self._watch(self.token, 1, "tabA")
        sent = await self._notify(self.model, unwatched)
        self.assertEqual([self.model], sent[0][1]["models"])

    async def test_one_frame_per_session_however_many_tabs_watch(self):
        await self._watch(self.token, 1, "tabA")
        await self._watch(self.token, 1, "tabB")
        sent = await self._notify()
        self.assertEqual(1, len(sent))
        self.assertEqual([self.token], sent[0][0])

    async def test_the_editors_own_session_is_told_too(self):
        """Unlike a form's ping, nobody is excluded: the editor's other tabs show the same
        records and must follow."""
        await self._watch(self.token, 1, "tabA")
        await self._watch(self.other, 2, "tabC")
        sent = await self._notify()
        self.assertEqual(sorted([self.token, self.other]), sent[0][0])

    async def test_closing_a_view_in_one_tab_keeps_its_sibling_watching(self):
        """Every tab of a session shares its token. Keyed by the token alone, one tab's
        unwatch removed the ONE entry both tabs relied on, and the other tab silently
        stopped updating."""
        await self._watch(self.token, 1, "tabA")
        await self._watch(self.token, 1, "tabB")
        await ws.unwatch_record(self.token, self.db, self.model, ws.MODEL_WATCH, 1, "tabA")
        self.assertEqual(1, len(await self._notify()))
        await ws.unwatch_record(self.token, self.db, self.model, ws.MODEL_WATCH, 1, "tabB")
        self.assertEqual([], await self._notify())

    async def test_a_closed_tab_takes_only_its_own_watches(self):
        await self._watch(self.token, 1, "tabA")
        await self._watch(self.token, 1, "tabB")
        await ws.clear_watches(self.token, self.db, 1, socket="tabA")
        self.assertEqual(1, len(await self._notify()))
        await ws.clear_watches(self.token, self.db, 1, socket="tabB")
        self.assertEqual([], await self._notify())

    async def test_a_model_watch_lights_the_presence_gate(self):
        """Nothing is looked up while nobody has anything open — and a live view counts."""
        await self._watch(self.token, 1, "tabA")
        self.assertTrue(await ws._db_has_watchers(self.db))

    async def test_a_record_ping_still_reaches_a_tab_scoped_form_watch(self):
        """Form watches are held per tab too; the record ping still addresses the token."""
        doc = f"rec-{uuid.uuid4().hex[:6]}"
        await ws.watch_record(self.token, self.db, self.model, doc, 1, "tabA")
        self._published.clear()
        await ws.notify_record_changed(self.model, doc)
        self.assertEqual([self.token], self._published[0][0])
        await ws.unwatch_record(self.token, self.db, self.model, doc, 1, "tabA")


class TestAnnouncement(LiveWatchBase):
    async def test_a_written_table_reaches_the_watchers_of_its_model(self):
        await self._watch(self.token, 1, "tabA", model="Contact")
        self._published.clear()
        await live_views.announce_changes(self.db, {get_model("Contact")._table_name.lower()})
        self.assertEqual([([self.token], {"type": "live_changed", "models": ["Contact"]})], self._published)
        await ws.unwatch_record(self.token, self.db, "Contact", ws.MODEL_WATCH, 1, "tabA")

    async def test_tables_of_no_watched_model_send_nothing(self):
        await self._watch(self.token, 1, "tabA")
        self._published.clear()
        await live_views.announce_changes(self.db, {"skip"})
        self.assertEqual([], self._published)


class TestLiveViewsGate(TestCase):
    """A screen stays current through a live view, never a poll of its own — and a `live:`
    declaration that cannot work is refused, since a wrong one fails silently."""

    def _polls(self, source, name="Widget.jsx"):
        import os
        import tempfile

        from fullfinity.engine.live_views_gate import check_live_view_polls

        with tempfile.TemporaryDirectory() as repo:
            src = os.path.join(repo, "app", "src")
            os.makedirs(src)
            with open(os.path.join(src, name), "w") as fh:
                fh.write(source)
            return check_live_view_polls(repo)

    def test_the_shipped_app_has_no_poll(self):
        import os

        from fullfinity.engine.live_views_gate import check_live_view_polls

        repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))))
        self.assertEqual([], check_live_view_polls(repo))

    def test_a_poll_is_refused(self):
        self.assertEqual(1, len(self._polls("useQuery({ queryKey: ['x'], refetchInterval: 15_000 });")))
        self.assertEqual(1, len(self._polls("export function useX({ refetchInterval = 30000 } = {}) {}")))

    def test_off_and_reasoned_exemptions_pass(self):
        self.assertEqual([], self._polls("useQuery({ refetchInterval: false });"))
        self.assertEqual([], self._polls("useQuery({ refetchInterval: 5000, // live-views: a payment provider's answer\n});"))
        self.assertEqual([], self._polls("useQuery({ refetchInterval: 5000 });", name="Widget.test.jsx"))

    def test_live_on_a_view_that_does_not_draw_it_is_refused(self):
        from fullfinity.engine.view_gate import check_live_declaration

        self.assertEqual([], check_live_declaration([{"live": True, "content": []}], "List", {"Contact"}))
        self.assertEqual(1, len(check_live_declaration([{"live": True}], "Form", {"Contact"})))
        self.assertIn("always live", check_live_declaration([{"live": True}], "Dashboard", {"Contact"})[0])

    def test_live_naming_no_model_is_refused(self):
        from fullfinity.engine.view_gate import check_live_declaration

        self.assertEqual([], check_live_declaration([{"live": ["Contact"]}], "Kanban", {"Contact"}))
        findings = check_live_declaration([{"live": ["Contct"]}], "Kanban", {"Contact"})
        self.assertEqual(1, len(findings))
        self.assertIn("Contct", findings[0])
        self.assertEqual(1, len(check_live_declaration([{"live": "Contact"}], "Kanban", {"Contact"})))


class TestRecordPingAfterCommit(LiveWatchBase):
    """A form watching its record hears about a write once it COMMITS. Sent at the write (as
    it was), the form's re-read could race the commit and come back with the old values."""

    async def _settle(self):
        import asyncio

        # As a real commit does: buffered writes are flushed, then the after-commit hooks run.
        await get_model("Contact").flush()
        await env_ctx.get().run_after_commit_hooks()
        if ws._record_ping_tasks:
            await asyncio.gather(*list(ws._record_ping_tasks))

    async def test_nothing_is_sent_before_the_commit(self):
        contact = await get_model("Contact").create(name=f"ping-{uuid.uuid4().hex[:6]}")
        await ws.watch_record(self.token, self.db, "Contact", str(contact.id), 999, "tabA")
        self._published.clear()
        await contact.update(name="renamed")
        self.assertEqual([], [m for _t, m in self._published if m.get("data", {}).get("kind") == "record_changed"])
        await self._settle()
        pings = [(t, m) for t, m in self._published if m.get("data", {}).get("kind") == "record_changed"]
        self.assertEqual([self.token], pings[0][0])
        self.assertEqual(str(contact.id), str(pings[0][1]["data"]["document"]))
        await ws.unwatch_record(self.token, self.db, "Contact", str(contact.id), 999, "tabA")

    async def test_a_rolled_back_write_pings_nobody(self):
        contact = await get_model("Contact").create(name=f"ping-{uuid.uuid4().hex[:6]}")
        await ws.watch_record(self.token, self.db, "Contact", str(contact.id), 999, "tabA")
        await contact.update(name="renamed")
        await get_model("Contact").flush()  # the write reaches the database…
        await env_ctx.get().run_after_rollback_hooks()  # …and the transaction rolls back
        await env_ctx.get().run_after_commit_hooks()
        self.assertEqual([], [m for _t, m in self._published if m.get("data", {}).get("kind") == "record_changed"])
        await ws.unwatch_record(self.token, self.db, "Contact", str(contact.id), 999, "tabA")


class TestAfterCommitHooksDrain(TestCase):
    async def test_a_hook_registered_by_a_hook_runs_in_the_same_pass(self):
        """The commit has happened; a hook that defers more work "until after commit" (a
        post-commit refresh pinging a record's viewers) must not wait for a commit that may
        never come."""
        env = env_ctx.get()
        ran = []

        async def inner():
            ran.append("inner")

        async def outer():
            ran.append("outer")
            env.after_commit(inner)

        env.after_commit(outer)
        await env.run_after_commit_hooks()
        self.assertEqual(["outer", "inner"], [r for r in ran if r in ("outer", "inner")])

