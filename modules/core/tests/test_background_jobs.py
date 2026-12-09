# SPDX-License-Identifier: Apache-2.0
"""The background-job queue (engine/jobs.py): what `enqueue` promises, and scheduled jobs running
through it.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_background_jobs
"""
import asyncio
from datetime import timedelta
from unittest import mock

from fullfinity.engine import jobs
from fullfinity.engine.base import current_job, enqueue, env_ctx, get_model, savepoint, utc_now, Q
from fullfinity.engine.context import elevate_ctx, system_ctx
from fullfinity.engine.testing import TestCase

# What the probe methods saw, one dict per call.
CALLS = []


def _seen(holder, *args):
    env = env_ctx.get()
    job = current_job()
    CALLS.append({
        "holder": holder, "args": args, "user": env.user_id, "companies": set(env.active_company_ids),
        "elevated": bool(elevate_ctx.get()), "system": bool(system_ctx.get()),
        "job": job.id if job else None, "attempt": job.attempt if job else None,
    })


async def job_probe(cls, *args):
    _seen(cls.__name__, *args)


async def job_record_probe(self, *args):
    _seen(self.id, *args)


async def job_failing_probe(cls, *args):
    _seen(cls.__name__, *args)
    raise RuntimeError("the probe failed on purpose")


class _Probes:
    """Puts the probe methods on Contact for the duration of a test."""

    def __enter__(self):
        Contact = get_model("Contact")
        self._patches = [
            mock.patch.object(Contact, "job_probe", classmethod(job_probe), create=True),
            mock.patch.object(Contact, "job_record_probe", job_record_probe, create=True),
            mock.patch.object(Contact, "job_failing_probe", classmethod(job_failing_probe), create=True),
        ]
        for patch in self._patches:
            patch.start()
        CALLS.clear()
        return Contact

    def __exit__(self, *exc):
        for patch in self._patches:
            patch.stop()


async def _empty_queue():
    """Start from an empty queue: fixtures queue jobs of their own (every queued message is one),
    and these tests read what is claimed and run."""
    await get_model("BackgroundJob").flush()
    await env_ctx.get().conn.execute("DELETE FROM backgroundjob WHERE state IN ('Queued', 'Running')")


class TestEnqueue(TestCase):
    async def setUp(self):
        await super().setUp()
        await _empty_queue()

    async def _job(self, job_id):
        return await get_model("BackgroundJob").filter(id=job_id).first()

    async def _make_runnable(self, job_id):
        """A retry waits out its backoff; tests do not."""
        await get_model("BackgroundJob").flush()
        await env_ctx.get().conn.execute(
            "UPDATE backgroundjob SET run_after = clock_timestamp() AT TIME ZONE 'UTC' - interval '1 second' "
            "WHERE id = $1", job_id)

    async def test_a_job_runs_as_the_user_and_companies_that_queued_it(self):
        with _Probes() as Contact:
            async with self.act_as_role("core_internal") as user:
                companies = set(env_ctx.get().active_company_ids)
                job = await enqueue(Contact.job_probe, 7, "seven", [1, 2], {"a": 1})
            self.assertEqual(job.state, "Queued")
            self.assertFalse(job.elevated, "queued outside elevate() but recorded as elevated")

            token = elevate_ctx.set(False)
            try:
                ran = await self.run_jobs()
            finally:
                elevate_ctx.reset(token)

        self.assertEqual(ran, [(job.id, "Done")], (await self._job(job.id)).traceback)
        self.assertEqual(len(CALLS), 1)
        call = CALLS[0]
        self.assertEqual(call["args"], (7, "seven", [1, 2], {"a": 1}))
        self.assertEqual(call["user"], user.id)
        self.assertEqual(call["companies"], companies)
        self.assertFalse(call["elevated"])
        self.assertFalse(call["system"])
        self.assertEqual(call["job"], job.id)
        done = await self._job(job.id)
        self.assertEqual(done.state, "Done")
        self.assertEqual(done.attempts, 1)
        self.assertIsNotNone(done.finished_at)

    async def test_a_record_method_runs_on_that_record_and_records_travel_as_arguments(self):
        with _Probes() as Contact:
            a = await Contact.create(name="Job Probe A")
            b = await Contact.create(name="Job Probe B")
            await enqueue(a[0].job_record_probe, b[0])
            await self.run_jobs()
        self.assertEqual(CALLS[0]["holder"], a.id)
        self.assertEqual(CALLS[0]["args"][0].id, b.id)

    async def test_a_job_whose_record_was_deleted_does_nothing(self):
        with _Probes() as Contact:
            a = await Contact.create(name="Job Probe Gone")
            job = await enqueue(a[0].job_record_probe)
            await a.delete()
            ran = await self.run_jobs()
        self.assertEqual(ran, [(job.id, "Done")])
        self.assertEqual(CALLS, [])

    async def test_a_failing_job_is_retried_with_backoff_then_ends_failed(self):
        with _Probes() as Contact:
            job = await enqueue(Contact.job_failing_probe, attempts=2)
            self.assertEqual(await self.run_jobs(), [(job.id, "Queued")])
            retry = await self._job(job.id)
            self.assertEqual(retry.state, "Queued")
            self.assertEqual(retry.attempts, 1)
            self.assertIn("the probe failed on purpose", retry.error)
            self.assertGreater(retry.run_after, utc_now() + timedelta(seconds=20),
                               "a failed job was made runnable again with no backoff")
            self.assertEqual(await self.run_jobs(), [], "a retry ran before its backoff passed")

            await self._make_runnable(job.id)
            self.assertEqual(await self.run_jobs(), [(job.id, "Failed")])
        failed = await self._job(job.id)
        self.assertEqual(failed.state, "Failed")
        self.assertEqual(failed.attempts, 2)
        self.assertIn("the probe failed on purpose", failed.error)
        self.assertIn("RuntimeError", failed.traceback)
        self.assertEqual([c["attempt"] for c in CALLS], [1, 2])

    async def test_one_call_runs_a_failing_job_once_however_long_the_call_takes(self):
        """A retry's backoff is real time. When jobs ahead of it took longer than the backoff, the
        same call ran the retry again and spent its attempts at once — a deploy test that counted
        attempts per call failed at random on a busy machine (fullfinity-core#284). A backoff
        already past stands in for that long call here."""
        from fullfinity.engine import jobs as _jobs

        self.addCleanup(setattr, _jobs, "BACKOFF_BASE", _jobs.BACKOFF_BASE)
        _jobs.BACKOFF_BASE = 0
        with _Probes() as Contact:
            job = await enqueue(Contact.job_failing_probe, attempts=3)
            self.assertEqual(await self.run_jobs(), [(job.id, "Queued")])
            self.assertEqual((await self._job(job.id)).attempts, 1)
            self.assertEqual(await self.run_jobs(), [(job.id, "Queued")])
            self.assertEqual(await self.run_jobs(), [(job.id, "Failed")])

    async def test_a_failed_job_can_be_retried_from_its_form(self):
        with _Probes() as Contact:
            job = await enqueue(Contact.job_failing_probe, attempts=1)
            await self.run_jobs()
            failed = await self._job(job.id)
            result = await failed.action_retry()
            self.assertEqual(result["color"], "green")
            again = await self._job(job.id)
            self.assertEqual((again.state, again.attempts), ("Queued", 0))

    async def test_a_job_queued_in_work_that_rolled_back_does_not_exist(self):
        with _Probes() as Contact:
            try:
                async with savepoint():
                    await enqueue(Contact.job_probe, key="rolled-back-probe")
                    raise RuntimeError("roll it back")
            except RuntimeError:
                pass
            left = await get_model("BackgroundJob").filter(key="rolled-back-probe").count()
            self.assertEqual(left, 0)
            self.assertEqual(await self.run_jobs(), [])

    async def test_one_job_per_key_runs_at_a_time_and_in_order(self):
        with _Probes() as Contact:
            first = await enqueue(Contact.job_probe, 1, key="probe-key")
            second = await enqueue(Contact.job_probe, 2, key="probe-key")
            other = await enqueue(Contact.job_probe, 3, key="other-key")
            conn = env_ctx.get().conn
            await get_model("BackgroundJob").flush()

            claimed = await jobs.claim(conn)
            self.assertEqual(claimed.id, first.id)
            nxt = await jobs.claim(conn)
            self.assertEqual(nxt.id, other.id, "a job of another key waited behind a running key")
            self.assertIsNone(await jobs.claim(conn), "a second job ran while its key was running")

            # The first one finishes; the second may now start.
            await jobs.run(env_ctx.get().db_name, claimed, jobs.savepoint_transaction)
            self.assertEqual((await jobs.claim(conn)).id, second.id)

    async def _lapse(self, conn, *ids):
        # The worker died: its heartbeat stopped and the lease lapsed.
        await conn.execute(
            "UPDATE backgroundjob SET lease_until = clock_timestamp() AT TIME ZONE 'UTC' - interval '1 second' "
            "WHERE id = ANY($1::bigint[])", list(ids))
        await jobs.release_lapsed(conn)

    async def test_a_job_whose_worker_stopped_runs_again_without_using_an_attempt(self):
        """A deploy's restart stopped scheduled runs mid-way ("Remake Blog Covers", "Partner
        Pipeline" on the hub); with one attempt each, they ended Failed for good, though the job
        had done nothing wrong and nothing of it was kept."""
        with _Probes() as Contact:
            once = await enqueue(Contact.job_probe, attempts=1)
            conn = env_ctx.get().conn
            await get_model("BackgroundJob").flush()
            self.assertEqual((await jobs.claim(conn)).id, once.id)
            await self._lapse(conn, once.id)
        job = await self._job(once.id)
        self.assertEqual((job.state, job.attempts, job.interruptions), ("Queued", 0, 1))

    async def test_a_job_whose_worker_keeps_stopping_is_failed_as_the_likely_cause(self):
        with _Probes() as Contact:
            job = await enqueue(Contact.job_probe, attempts=5)
            conn = env_ctx.get().conn
            await get_model("BackgroundJob").flush()
            for n in range(1, jobs.MAX_INTERRUPTIONS + 1):
                self.assertEqual((await jobs.claim(conn)).id, job.id)
                await self._lapse(conn, job.id)
                state = (await self._job(job.id)).state
                self.assertEqual(state, "Failed" if n == jobs.MAX_INTERRUPTIONS else "Queued", n)
        failed = await self._job(job.id)
        self.assertEqual(failed.interruptions, jobs.MAX_INTERRUPTIONS)
        self.assertIn("may be what stops it", failed.error)

    async def test_a_job_that_must_wait_is_handed_back_without_using_an_attempt(self):
        async def gate(conn, job):
            raise jobs.Deferred("a module operation is in progress")

        with _Probes() as Contact:
            job = await enqueue(Contact.job_probe)
            await get_model("BackgroundJob").flush()
            claimed = await jobs.claim(env_ctx.get().conn)
            state = await jobs.run(env_ctx.get().db_name, claimed, jobs.savepoint_transaction, gate=gate)
        self.assertEqual(state, "Queued")
        back = await self._job(job.id)
        self.assertEqual((back.state, back.attempts), ("Queued", 0))
        self.assertEqual(CALLS, [])

    async def test_what_cannot_be_found_again_by_name_is_refused(self):
        with _Probes() as Contact:
            with self.assertRaises(TypeError):
                await enqueue(lambda: None)
            with self.assertRaises(TypeError):
                await enqueue(Contact.job_probe, object())

    async def test_a_job_queued_as_the_system_runs_as_the_bot_whoever_asked(self):
        with _Probes() as Contact:
            async with self.act_as_role("core_internal"):
                job = await enqueue(Contact.job_probe, as_system=True)
            self.assertTrue(job.elevated and job.system)
            await self.run_jobs()
        self.assertEqual((CALLS[0]["user"], CALLS[0]["system"]), (1, True))

    async def test_running_jobs_leaves_the_tests_own_user_as_it_was(self):
        env = env_ctx.get()
        before = (env.user_id, env.user, env.active_company_ids)
        with _Probes() as Contact:
            await enqueue(Contact.job_probe, as_system=True)
            await self.run_jobs()
        self.assertEqual((env.user_id, env.user, env.active_company_ids), before)

    async def test_a_titled_job_hands_its_progress_task_to_the_caller(self):
        with _Probes() as Contact:
            job = await enqueue(Contact.job_probe, title="Probing")
        self.assertEqual(job.progress_result(), {"type": "progress", "task": job.progress_task})
        self.assertTrue(job.progress_task)
        self.assertEqual(job.name, "Probing")


class TestScheduledJobsRunThroughTheQueue(TestCase):
    async def setUp(self):
        await super().setUp()
        await _empty_queue()

    async def _cron(self, method="job_probe", **vals):
        registry = await get_model("ModelRegistry").filter(name="Contact").first()
        return (await get_model("CronJob").create(
            name=vals.pop("name", "Probe Cron"), model=registry.id, method=method,
            frequency=1, frequency_unit="Hours", **vals))[0]

    async def test_a_scheduled_run_is_the_system_elevated_and_stamps_the_job(self):
        from fullfinity.engine.scheduler import queue_cron_run

        with _Probes():
            cron = await self._cron()
            job = await queue_cron_run(cron)
            self.assertEqual((await get_model("CronJob").filter(id=cron.id).first()).status, "Queued")
            self.assertEqual((job.key, job.cron_id, job.max_attempts), (f"cron:{cron.id}", cron.id, 1))
            self.assertIsNone(await queue_cron_run(cron), "a second run was queued while one was waiting")
            await self.run_jobs()
        self.assertEqual(len(CALLS), 1)
        self.assertEqual(CALLS[0]["user"], 1)
        self.assertTrue(CALLS[0]["system"], "a scheduled run did not run in system context")
        after = await get_model("CronJob").filter(id=cron.id).first()
        self.assertEqual(after.status, "Scheduled")
        self.assertIsNotNone(after.last_run)
        self.assertGreater(after.next_run, utc_now(), "the job is due again at once")
        runs = await get_model("BackgroundJob").filter(Q(cron=cron.id)).all()
        self.assertEqual([r.state for r in runs], ["Done"])

    async def test_a_failing_scheduled_run_is_recorded_and_not_retried(self):
        from fullfinity.engine.scheduler import queue_cron_run

        with _Probes():
            cron = await self._cron(method="job_failing_probe")
            job = await queue_cron_run(cron)
            self.assertEqual(await self.run_jobs(), [(job.id, "Failed")])
        run = await get_model("BackgroundJob").filter(id=job.id).first()
        self.assertIn("the probe failed on purpose", run.error)
        after = await get_model("CronJob").filter(id=cron.id).first()
        self.assertEqual(after.status, "Scheduled")
        self.assertGreater(after.next_run, utc_now(),
                           "a failed run made its job due again at once — a retry by another name")

    async def test_a_misconfigured_scheduled_job_fails_its_run_rather_than_the_sweep(self):
        from fullfinity.engine.scheduler import queue_cron_run

        cron = await self._cron(method="no_such_probe_method")
        job = await queue_cron_run(cron)
        # A definition the worker started after (one made after it waits for newer code first:
        # TestAJobQueuedByNewerCodeWaitsForIt).
        with mock.patch.object(jobs, "PROCESS_STARTED", utc_now().replace(tzinfo=None) + timedelta(hours=1)):
            self.assertEqual(await self.run_jobs(), [(job.id, "Failed")])
        run = await get_model("BackgroundJob").filter(id=job.id).first()
        self.assertIn("no_such_probe_method", run.error)

    async def test_code_can_bring_a_scheduled_job_forward(self):
        cron = await self._cron()
        self.assertIsNotNone(await cron.queue_run())
        self.assertIsNone(await cron.queue_run(), "a second run was queued while one waits")
        idle = await self._cron(name="Switched Off", active=False)
        self.assertIsNone(await idle.queue_run(), "a switched-off job was run")

    async def test_finished_jobs_are_forgotten_after_their_time(self):
        BackgroundJob = get_model("BackgroundJob")
        with _Probes() as Contact:
            old = await enqueue(Contact.job_probe)
            recent = await enqueue(Contact.job_probe)
            await self.run_jobs()
        await BackgroundJob.flush()
        await env_ctx.get().conn.execute(
            "UPDATE backgroundjob SET finished_at = finished_at - interval '4 days' WHERE id = $1", old.id)
        await BackgroundJob.cron_prune()
        left = {j.id for j in await BackgroundJob.filter(id__in=[old.id, recent.id]).all()}
        self.assertEqual(left, {recent.id})


class TestAJobQueuedByNewerCodeWaitsForIt(TestCase):
    """An update queues its jobs while the workers it replaces are still running, and one of them
    claimed each within a minute and failed it for good ("has no method named …"): the work the
    update queued never ran."""

    async def setUp(self):
        await super().setUp()
        await _empty_queue()

    async def _queued_by_newer_code(self):
        with _Probes() as Contact:
            job = await enqueue(Contact.job_probe)
        await get_model("BackgroundJob").flush()
        await env_ctx.get().conn.execute(
            "UPDATE backgroundjob SET method = 'job_only_newer_code_has' WHERE id = $1", job.id)
        return job

    async def test_it_is_handed_back_unstarted_for_a_worker_that_has_the_code(self):
        job = await self._queued_by_newer_code()
        self.assertEqual(await self.run_jobs(), [(job.id, "Queued")])
        row = await env_ctx.get().conn.fetchrow(
            "SELECT state, attempts, held_reason, run_after > now() AT TIME ZONE 'UTC' AS later "
            "FROM backgroundjob WHERE id = $1", job.id)
        self.assertEqual((row["state"], row["attempts"]), ("Queued", 0), "the attempt was counted")
        self.assertIn("newer code", row["held_reason"])
        self.assertTrue(row["later"], "it was handed back to be claimed again at once")

    async def test_one_older_than_the_worker_still_fails(self):
        job = await self._queued_by_newer_code()
        with mock.patch.object(jobs, "PROCESS_STARTED", utc_now().replace(tzinfo=None) + timedelta(hours=1)):
            self.assertEqual(await self.run_jobs(), [(job.id, "Failed")])

    async def _scheduled_run_of_a_new_definition(self):
        """What a deploy leaves for its old workers: a scheduled job the update just added, due at
        once, naming a method only the new code has. Each one failed at the deploy (on Dec 3 and
        Dec 5, every scheduled job those deploys added) until the restart a minute later."""
        from fullfinity.engine.scheduler import queue_cron_run

        registry = await get_model("ModelRegistry").filter(model="Contact").first()
        cron = (await get_model("CronJob").create(
            identifier="job_only_newer_code_has_cron", name="Newer Code's Job", model=registry.id,
            method="job_only_newer_code_has", frequency=1, frequency_unit="Days", active=True))[0]
        return cron, await queue_cron_run(cron)

    async def test_a_scheduled_job_the_update_added_waits_for_the_new_code(self):
        _cron, job = await self._scheduled_run_of_a_new_definition()
        with mock.patch.object(jobs, "PROCESS_STARTED", utc_now().replace(tzinfo=None) - timedelta(hours=1)):
            self.assertEqual(await self.run_jobs(), [(job.id, "Queued")])
        row = await get_model("BackgroundJob").filter(id=job.id).first()
        self.assertEqual(row.attempts, 0, "the attempt was counted")

    async def test_a_scheduled_job_older_than_the_worker_naming_nothing_still_fails(self):
        _cron, job = await self._scheduled_run_of_a_new_definition()
        with mock.patch.object(jobs, "PROCESS_STARTED", utc_now().replace(tzinfo=None) + timedelta(hours=1)):
            self.assertEqual(await self.run_jobs(), [(job.id, "Failed")])

    async def test_a_new_definition_naming_nothing_fails_once_a_deploy_would_be_over(self):
        # A typo made after the worker started: it waits out a deploy's length, then is reported.
        cron, job = await self._scheduled_run_of_a_new_definition()
        await get_model("CronJob").flush()
        await env_ctx.get().conn.execute(
            "UPDATE cronjob SET created_date = created_date - interval '20 minutes' WHERE id = $1",
            cron.id)
        with mock.patch.object(jobs, "PROCESS_STARTED", utc_now().replace(tzinfo=None) - timedelta(hours=1)):
            self.assertEqual(await self.run_jobs(), [(job.id, "Failed")])


class TestFailedJobsAreRetriedTogether(TestCase):
    async def test_the_ticked_failed_jobs_go_back_on_the_queue_and_the_rest_are_counted(self):
        J = get_model("BackgroundJob")
        failed = await J.create([{"name": f"Probe {n}", "model_name": "Contact", "method": "job_probe",
                                  "state": "Failed", "attempts": 5, "error": "boom"} for n in range(2)])
        done = await J.create(name="Probe done", model_name="Contact", method="job_probe", state="Done")
        result = await J.action_retry_failed(list(failed) + list(done))
        self.assertEqual(result["color"], "orange")
        self.assertIn("2 jobs are back on the queue.", result["message"])
        self.assertIn("1 was left as it is", result["message"])
        for job in await J.filter(id__in=[j.id for j in failed]).all():
            self.assertEqual((job.state, job.attempts, job.error or None), ("Queued", 0, None))
        self.assertEqual((await J.filter(id=done.id).first()).state, "Done")


class TestTheRunnerCannotRunAJobTwice(TestCase):
    async def test_the_heartbeat_keeps_renewing_while_the_event_loop_is_blocked(self):
        """A job that blocks the event loop (heavy CPU work, a synchronous library) used to stop
        the heartbeat that shared the loop: the lease lapsed and the job was started again while
        it was still running. The heartbeat now has a thread of its own."""
        import time as _time

        beat = jobs.Heartbeat()
        beat.every = 0.02
        renewed = []

        async def record(connections, db_name, pairs):
            renewed.append((db_name, list(pairs)))

        beat._renew = record
        job = jobs.Claimed(id=7, name="probe", model_name="Contact", method="job_probe", record_ref=None,
                           args=[], key=None, attempts=1, max_attempts=1, user_id=None, company_ids=[],
                           acting_company=None, elevated=False, system=True, progress_task=None,
                           cron_id=None, started_at=utc_now())
        beat.add("probe_db", job)
        try:
            _time.sleep(0.3)   # the event loop is blocked for the whole of this
        finally:
            beat.remove("probe_db", job)
        self.assertGreaterEqual(len(renewed), 3, "the lease was not renewed while the loop was blocked")
        self.assertEqual(renewed[0], ("probe_db", [(7, 1)]))

    async def test_the_dispatcher_never_runs_more_than_the_limit_for_one_database(self):
        """Counted at the claim: a job that counted itself once its task started let the dispatcher
        claim past the limit in the meantime (seen running 3 against a limit of 2)."""
        from fullfinity.engine import scheduler

        claimed = iter(range(1, 100))

        async def fake_claim(db_name):
            return jobs.Claimed(id=next(claimed), name="x", model_name="Contact", method="job_probe",
                                record_ref=None, args=[], key=None, attempts=1, max_attempts=1, user_id=None,
                                company_ids=[], acting_company=None, elevated=False, system=True,
                                progress_task=None, cron_id=None, started_at=utc_now())

        release = asyncio.Event()

        async def fake_run(db_name, job):
            await release.wait()

        with mock.patch.object(scheduler, "_claim", fake_claim), mock.patch.object(scheduler, "_run", fake_run), \
                mock.patch.object(scheduler, "_running", set()), mock.patch.object(scheduler, "_running_by_db", {}), \
                mock.patch.object(scheduler, "_wanted", {}), mock.patch.object(scheduler, "_wake_event", asyncio.Event()), \
                mock.patch.object(jobs, "per_database_limit", lambda: 2):
            dispatcher = asyncio.create_task(scheduler._dispatch())
            scheduler._want("one_db")
            for _ in range(5):
                await asyncio.sleep(0)
            running = len(scheduler._running)
            release.set()
            dispatcher.cancel()
        self.assertEqual(running, 2)

    def test_one_database_never_takes_its_whole_pool(self):
        from fullfinity.engine.config import get_config
        self.assertLess(jobs.per_database_limit(), int(get_config("DB_POOL_MAX_CONNECTIONS", 10) or 10))


class TestWorkAPersonStartsStartsAtOnce(TestCase):
    async def setUp(self):
        await super().setUp()
        await _empty_queue()

    def _starts_here(self):
        return [getattr(h, "_starts_job", None) for h in env_ctx.get()._after_commit_hooks
                if getattr(h, "_starts_job", None)]

    async def test_a_job_a_person_queues_starts_where_they_queued_it(self):
        with _Probes() as Contact:
            async with self.act_as_role("core_internal"):
                job = await enqueue(Contact.job_probe)
                system_work = await enqueue(Contact.job_probe, as_system=True)
                later = await enqueue(Contact.job_probe, at=utc_now() + timedelta(hours=1))
        self.assertIn(job.id, self._starts_here())
        self.assertIn(system_work.id, self._starts_here(),
                      "a person pressed the button; what the work runs as does not change that")
        self.assertNotIn(later.id, self._starts_here(), "a job for later started now")

    async def test_work_the_system_queues_waits_for_the_runner(self):
        from fullfinity.engine.models import system_context
        with _Probes() as Contact, system_context():
            job = await enqueue(Contact.job_probe)
        self.assertNotIn(job.id, self._starts_here())

    async def test_a_worker_takes_a_few_at_once_and_a_chain_always_follows_on(self):
        started = []

        async def fake(db_name, job_id):
            started.append(job_id)

        with mock.patch.object(jobs, "_run_here", fake), mock.patch.object(jobs, "_local_count", 0):
            self.assertTrue(jobs.run_here("db", 1))
            self.assertTrue(jobs.run_here("db", 2))
            self.assertFalse(jobs.run_here("db", 3), "past its limit a worker leaves the job to the runner")
            self.assertTrue(jobs.run_here("db", 4, chained=True), "an import's next round lost its place")
            with mock.patch.object(jobs, "IN_RUNNER", True):
                self.assertFalse(jobs.run_here("db", 5, chained=True))
            await asyncio.sleep(0)
        self.assertEqual(sorted(started), [1, 2, 4])

    async def test_a_job_is_claimed_by_id_only_when_it_may_run(self):
        with _Probes() as Contact:
            first = await enqueue(Contact.job_probe, key="by-id")
            second = await enqueue(Contact.job_probe, key="by-id")
            await get_model("BackgroundJob").flush()
            conn = env_ctx.get().conn
            self.assertIsNone(await jobs.claim(conn, job_id=second.id), "it jumped the job queued before it")
            self.assertEqual((await jobs.claim(conn, job_id=first.id)).id, first.id)
            self.assertIsNone(await jobs.claim(conn, job_id=first.id), "one job was claimed twice")


class TestAdministratorsHearAboutFailures(TestCase):
    async def setUp(self):
        await super().setUp()
        self.admin = await self.ensure_admin_user()
        await _empty_queue()
        await get_model("BackgroundJob").flush()
        await env_ctx.get().conn.execute("UPDATE backgroundjob SET state = 'Done' WHERE state = 'Failed'")

    async def _notes(self):
        return await get_model("Message").filter(
            Q(model="BackgroundJob") & Q(name="Background jobs need attention")).all()

    async def test_nothing_is_said_on_a_day_nothing_failed(self):
        self.assertEqual(await get_model("BackgroundJob").cron_report_failures(), 0)
        self.assertEqual(await self._notes(), [])

    async def test_one_notice_names_the_failures_and_reaches_the_administrators(self):
        admin = self.admin
        with _Probes() as Contact:
            for _ in range(5):
                await enqueue(Contact.job_failing_probe, attempts=1)
            await self.run_jobs()
        self.assertEqual(await get_model("BackgroundJob").cron_report_failures(), 5)
        (note,) = await self._notes()
        self.assertIn("5 background jobs failed", note.content)
        self.assertIn("and 2 more", note.content, "the notice grew with the number of failures")
        await note.fetch_related("contacts")
        self.assertIn(admin.contact_id, [c.id for c in note.contacts], "the administrator was not told")

    async def test_a_job_held_back_for_more_than_a_day_is_reported_with_why(self):
        with _Probes() as Contact:
            job = await enqueue(Contact.job_probe)
        await get_model("BackgroundJob").flush()
        await env_ctx.get().conn.execute(
            "UPDATE backgroundjob SET held_reason = $2, created_date = created_date - interval '2 days' "
            "WHERE id = $1", job.id, "The Enterprise licence has lapsed.")
        self.assertEqual(await get_model("BackgroundJob").cron_report_failures(), 1)
        (note,) = await self._notes()
        self.assertIn("The Enterprise licence has lapsed.", note.content)

    async def test_a_job_handed_back_says_why(self):
        async def gate(conn, job):
            raise jobs.Deferred("An app is being installed, updated or removed.")

        with _Probes() as Contact:
            job = await enqueue(Contact.job_probe)
            await get_model("BackgroundJob").flush()
            claimed = await jobs.claim(env_ctx.get().conn)
            await jobs.run(env_ctx.get().db_name, claimed, jobs.savepoint_transaction, gate=gate)
        back = await get_model("BackgroundJob").filter(id=job.id).first()
        self.assertEqual(back.held_reason, "An app is being installed, updated or removed.")
