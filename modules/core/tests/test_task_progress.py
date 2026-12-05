# SPDX-License-Identifier: Apache-2.0
"""Long-running work reports its progress through one mechanism (engine/task_progress.py).

Pinned here: the state is kept on the server and listed again for a reload; every message is
the WHOLE state with a seq that only rises; updates are coalesced but the end goes at once;
only the owner reads a task by id, and a task about a record is shown on that record's form to
everyone who can read the record — and to nobody who cannot; silence reads as stalled; and an
outcome nobody saw goes to the bell. Then the import, which runs on it.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k task_progress
"""
import asyncio
import csv
import os
import tempfile
import uuid

from fastapi import HTTPException

from fullfinity.engine import task_progress, websocket
from fullfinity.engine.base import Progress, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.models import elevate
from fullfinity.engine.testing import TestCase


class _Sent:
    """Captures what the task sends, and decides which users have a tab open."""

    def __init__(self, test, online=()):
        self.frames = []
        self.online = set(online)
        real_tokens, real_publish = websocket.tokens_for_users, websocket.publish_to_tokens

        async def tokens(user_ids, db_name=None):
            return [f"tok-{u}" for u in user_ids if u in self.online]

        async def publish(tokens, message):
            self.frames.append((list(tokens), message))

        websocket.tokens_for_users, websocket.publish_to_tokens = tokens, publish
        test.addCleanup(lambda: setattr(websocket, "tokens_for_users", real_tokens))
        test.addCleanup(lambda: setattr(websocket, "publish_to_tokens", real_publish))

    def states(self):
        return [m["data"]["task"] for _tokens, m in self.frames]


class TaskProgressTest(TestCase):
    async def _staff(self):
        with elevate():
            user = (await get_model("User").create(
                name="Progress Person", email=f"{uuid.uuid4().hex[:8]}@progress.example",
                hashed_password="x"))[0]
            group = await get_model("Group").filter(identifier="core_internal").first()
            await user.update(groups=[["link", [group.id]]])
        return user

    async def _as(self, online=True):
        user = await self._staff()
        self.act_as(user)
        sent = _Sent(self, online=[user.id] if online else [])
        return user, sent

    async def test_a_task_is_kept_and_listed_for_its_owner(self):
        user, sent = await self._as()
        progress = await Progress.start("Importing contacts.csv", data={"kind": "import"})
        self.assertEqual(progress.result(), {"type": "progress", "task": progress.id})
        listed = await task_progress.user_tasks(user.id)
        self.assertEqual([s["id"] for s in listed], [progress.id])
        self.assertEqual(listed[0]["status"], "running")
        self.assertEqual(listed[0]["data"], {"kind": "import"})
        self.assertEqual(sent.frames[0][0], [f"tok-{user.id}"])

    async def test_every_message_is_the_whole_state_with_a_rising_seq(self):
        _user, sent = await self._as()
        progress = await Progress.start("Rebuilding")
        await progress.step("Creating the server", done=1, total=4)
        await asyncio.sleep(task_progress._MIN_INTERVAL + 0.2)
        await progress.succeed("Rebuilt.")
        states = sent.states()
        seqs = [s["seq"] for s in states]
        self.assertEqual(seqs, sorted(set(seqs)))
        for state in states:
            for key in ("id", "title", "status", "step", "done", "total", "seq", "now", "stalled"):
                self.assertIn(key, state)
        self.assertEqual(states[-1]["status"], "succeeded")
        self.assertEqual(states[-1]["done"], 4, "a finished count reads as complete")

    async def test_updates_are_coalesced_and_the_end_goes_at_once(self):
        _user, sent = await self._as()
        progress = await Progress.start("Importing")
        for done in range(1, 50):
            await progress.step("Importing rows", done=done, total=100)
        # The first step goes out; the rest wait for the interval and collapse into one.
        self.assertLessEqual(len(sent.frames), 2)
        await progress.fail("The file could not be read.")
        last = sent.states()[-1]
        self.assertEqual((last["status"], last["reason"], last["done"]), ("failed", "The file could not be read.", 49))
        await asyncio.sleep(task_progress._MIN_INTERVAL + 0.2)
        self.assertEqual(sent.states()[-1]["status"], "failed", "a late coalesced update must not follow the end")
        stored = await task_progress.get_task(progress.id)
        self.assertEqual(stored["status"], "failed")

    async def test_only_the_owner_reads_a_task(self):
        from fullfinity.engine.api.api import progress_get, progress_list

        _owner, _sent = await self._as()
        progress = await Progress.start("Backing up")
        self.assertEqual((await progress_get(progress.id))["id"], progress.id)
        self.act_as(await self._staff())
        with self.assertRaises(HTTPException) as caught:
            await progress_get(progress.id)
        self.assertEqual(caught.exception.status_code, 404)
        self.assertEqual((await progress_list())["tasks"], [])

    async def test_a_resumed_task_carries_on_from_its_stored_state(self):
        _user, sent = await self._as()
        progress = await Progress.start("Restoring", step="Waiting to start")
        again = await Progress.resume(progress.id)
        await again.step("Loading the data")
        self.assertEqual(sent.states()[-1]["step"], "Loading the data")
        self.assertGreater(sent.states()[-1]["seq"], sent.states()[0]["seq"])
        self.assertIsNone(await Progress.resume("0" * 32))

    async def test_silence_reads_as_stalled(self):
        await self._as()
        progress = await Progress.start("Building", stale_after=60)
        state = progress.state
        self.assertFalse(task_progress.public_state(state)["stalled"])
        state["updated_at"] -= 61
        self.assertTrue(task_progress.public_state(state)["stalled"])
        state["status"] = "succeeded"
        self.assertFalse(task_progress.public_state(state)["stalled"], "a finished task never stalls")

    async def test_a_dismissed_task_is_no_longer_listed(self):
        user, _sent = await self._as()
        progress = await Progress.start("Exporting")
        await progress.succeed("Exported.")
        self.assertEqual(len(await task_progress.user_tasks(user.id)), 1)
        await task_progress.dismiss_task(progress.id, user.id)
        self.assertEqual(await task_progress.user_tasks(user.id), [])
        self.assertIsNotNone(await task_progress.get_task(progress.id), "the page can still read it by id")

    async def test_an_outcome_nobody_saw_goes_to_the_bell(self):
        user, _sent = await self._as(online=False)
        progress = await Progress.start("Importing contacts.csv")
        await progress.succeed("12 created, 0 updated, 0 failed.")
        await user.fetch_related("contact")
        notes = await get_model("Message").filter(
            model="Contact", document=user.contact_id, message_type="Note").prefetch_related(
            "notified_contacts").all()
        self.assertEqual([n.name for n in notes], ["12 created, 0 updated, 0 failed."])
        self.assertIn(user.contact_id, [c.id for c in notes[0].notified_contacts])

    async def test_an_outcome_seen_in_a_tab_does_not_go_to_the_bell(self):
        user, _sent = await self._as(online=True)
        progress = await Progress.start("Importing contacts.csv")
        await progress.fail("The file is empty.")
        await user.fetch_related("contact")
        self.assertEqual(await get_model("Message").filter(
            model="Contact", document=user.contact_id, message_type="Note").count(), 0)

    async def test_system_work_has_no_owner(self):
        env = env_ctx.get()
        original = env.user_id
        env.user_id = 1
        self.addCleanup(lambda: setattr(env, "user_id", original))
        sent = _Sent(self, online=[1])
        progress = await Progress.start("Building")
        self.assertIsNone(progress.state["owner"])
        self.assertEqual(sent.frames, [])


class RecordTaskTest(TaskProgressTest):
    """A task about a record is shown by that record's form, to anyone who can read the record."""

    def _watchers(self, watchers):
        """Which tabs have a record's form open: ``(user_id, token)`` pairs."""
        real = websocket.record_watchers

        async def fake(db_name, model, document):
            return [(str(uid), token) for uid, token in watchers]

        websocket.record_watchers = fake
        self.addCleanup(lambda: setattr(websocket, "record_watchers", real))

    async def _contact(self):
        with elevate():
            return (await get_model("Contact").create(name=f"Progress {uuid.uuid4().hex[:6]}"))[0]

    async def test_the_records_form_lists_it_for_anyone_who_can_read_the_record(self):
        from fullfinity.engine.api.api import progress_record

        contact = await self._contact()
        owner, _sent = await self._as()
        progress = await Progress.start("Merging duplicates", record=contact, step="Comparing")
        async with self.act_as_role("core_internal"):
            listed = (await progress_record("Contact", contact.id))["tasks"]
        self.assertEqual([(s["id"], s["step"], s["owner"]) for s in listed],
                         [(progress.id, "Comparing", owner.id)])

    async def test_someone_who_cannot_read_the_record_gets_nothing(self):
        from fullfinity.engine.api.api import progress_dismiss, progress_record

        contact = await self._contact()
        await self._as()
        progress = await Progress.start("Merging duplicates", record=contact)
        # A customer on the portal reads only their own company's contacts (a record rule).
        async with self.act_as_role("core_portal"):
            outsider = env_ctx.get().user_id
            self.assertEqual(await progress_record("Contact", contact.id), {"tasks": []})
            self.assertEqual(await progress_record("NoSuchModel", contact.id), {"tasks": []})
            with self.assertRaises(HTTPException) as caught:
                await progress_dismiss(progress.id)
            self.assertEqual(caught.exception.status_code, 404)
        # ...and their tab, though it has the record open, is sent nothing about it.
        self._watchers([(outsider, "tok-outsider")])
        sent = _Sent(self)
        await progress.step("Merging", done=1, total=2)
        self.assertFalse([tokens for tokens, _m in sent.frames if "tok-outsider" in tokens])

    async def test_a_reader_with_the_form_open_receives_every_update(self):
        from fullfinity.engine.api.api import progress_record

        contact = await self._contact()
        owner, _sent = await self._as(online=False)
        progress = await Progress.start("Merging duplicates", record=contact)
        async with self.act_as_role("core_internal"):
            reader = env_ctx.get().user_id
            await progress_record("Contact", contact.id)
        self._watchers([(reader, "tok-reader")])
        sent = _Sent(self)
        await progress.fail("Two of them are linked to invoices.")
        self.assertEqual(sent.frames[-1][0], ["tok-reader"])
        self.assertEqual(sent.states()[-1]["status"], "failed")
        self.assertEqual(sent.states()[-1]["reason"], "Two of them are linked to invoices.")

    async def test_starting_one_pings_the_records_open_forms_with_its_ids_only(self):
        contact = await self._contact()
        self._watchers([(999999, "tok-anyone")])
        await self._as(online=False)
        sent = _Sent(self)
        await Progress.start("Merging duplicates", record=contact, step="Secret words")
        pings = [m for tokens, m in sent.frames if tokens == ["tok-anyone"]]
        self.assertEqual(pings, [task_progress.record_progress_ping("Contact", contact.id)])
        self.assertNotIn("Secret words", str(pings))

    async def test_an_ending_seen_by_a_reader_is_not_listed_for_them_again(self):
        from fullfinity.engine.api.api import progress_dismiss, progress_record

        contact = await self._contact()
        await self._as()
        progress = await Progress.start("Merging duplicates", record=contact)
        await progress.succeed("Merged 3 contacts.")
        async with self.act_as_role("core_internal"):
            self.assertEqual(len((await progress_record("Contact", contact.id))["tasks"]), 1)
            await progress_dismiss(progress.id)
            self.assertEqual((await progress_record("Contact", contact.id))["tasks"], [])

    async def test_a_user_a_module_vouches_for_receives_every_update_until_the_word_lapses(self):
        contact = await self._contact()
        owner, _sent = await self._as(online=False)
        follower = await self._staff()
        progress = await Progress.start("Merging duplicates", record=contact)
        # Vouched for by a module's own route — on every tab, with no form open.
        await task_progress.watch_record_tasks("Contact", contact.id, follower.id)
        listed = await task_progress.record_tasks("Contact", contact.id, follower.id, reader=False)
        self.assertEqual([s["id"] for s in listed], [progress.id])
        sent = _Sent(self, online=[follower.id])
        await progress.step("Merging", done=1, total=2)
        await asyncio.sleep(task_progress._MIN_INTERVAL + 0.2)
        self.assertEqual(sent.frames[-1][0], [f"tok-{follower.id}"])
        self.assertEqual(sent.states()[-1]["step"], "Merging")
        # A task started later on the record reaches them too, its whole state at once.
        later = await Progress.start("Re-indexing", record=contact)
        self.assertEqual(sent.states()[-1]["id"], later.id)
        # Once the word lapses (or is withdrawn), nothing more.
        await task_progress.unwatch_record_tasks("Contact", contact.id, follower.id)
        before = len(sent.frames)
        await progress.succeed("Merged.")
        self.assertEqual(len(sent.frames), before)
        await task_progress.watch_record_tasks("Contact", contact.id, follower.id, seconds=-1)
        self.assertEqual(await task_progress.vouched_watchers("Contact", contact.id), set())

    async def test_a_discarded_task_leaves_its_record(self):
        contact = await self._contact()
        await self._as()
        progress = await Progress.start("Merging duplicates", record=contact)
        self.assertTrue(await task_progress.record_has_tasks("Contact", contact.id))
        await progress.discard()
        self.assertFalse(await task_progress.record_has_tasks("Contact", contact.id))


class BackgroundImportTest(TestCase):
    """An import runs on the server as a Progress task, so it survives the page that started it."""

    def _write_csv(self, rows):
        fd, path = tempfile.mkstemp(suffix=".csv")
        with os.fdopen(fd, "w", newline="") as f:
            csv.writer(f).writerows(rows)
        self.addCleanup(os.remove, path)
        return path

    async def test_an_import_reports_its_rounds_counts_and_failed_rows(self):
        from fullfinity.engine.api.api import (
            _cleanup_import_session, _parse_upload_to_store, import_outcome, import_run,
        )

        user = await TaskProgressTest._staff(self)
        with elevate():
            await user.update(groups=[["link", [(await get_model("Group").filter(identifier="core_admin").first()).id]]])
        self.act_as(user)
        sent = _Sent(self, online=[user.id])
        path = self._write_csv([
            ["Name", "Email", "Country"],
            ["zzp One", "zzp_one@example.com", ""],
            ["zzp Two", "zzp_two@example.com", "Nowhereland"],   # no such country: this row fails
            ["zzp Three", "zzp_three@example.com", ""],
        ])
        token = uuid.uuid4().hex
        self.addCleanup(_cleanup_import_session, token)
        _parse_upload_to_store(path, ".csv", token)

        started = await import_run("Contact", token, {"fields": ["name", "email", "country"], "file_name": "people.csv"})
        progress = await Progress.resume(started["task"])
        self.assertEqual(progress.state["title"], "Importing people.csv")
        self.assertEqual(progress.state["data"]["kind"], "import")

        # Each round is a background job, queued by the request and by the round before it.
        from fullfinity.engine.api import api
        real_rows = api._BACKGROUND_ROUND_ROWS
        api._BACKGROUND_ROUND_ROWS = 2
        self.addCleanup(lambda: setattr(api, "_BACKGROUND_ROUND_ROWS", real_rows))
        self.assertEqual(await get_model("Contact").filter(email="zzp_three@example.com").count(), 0,
                         "the import ran inside the request")
        ran = await self.run_jobs()
        rounds = await get_model("BackgroundJob").filter(
            model_name="Attachment", method="run_import_round").order_by("id ASC").all()
        self.assertEqual([r.state for r in rounds], ["Done", "Done"], "one job per round of two rows")
        self.assertTrue({r.id for r in rounds} <= {job_id for job_id, _state in ran})

        final = sent.states()[-1]
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual((final["done"], final["total"]), (3, 3))
        self.assertEqual({k: final["data"][k] for k in ("created", "updated", "failed")},
                         {"created": 2, "updated": 0, "failed": 1})
        errors = (await import_outcome("Contact", token))["errors"]
        self.assertEqual([e["row"] for e in errors], [3])
        self.assertTrue(await get_model("Contact").filter(email="zzp_three@example.com").first())
