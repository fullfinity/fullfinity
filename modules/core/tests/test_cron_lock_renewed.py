# SPDX-License-Identifier: Apache-2.0
"""A job's run lock outlives the job by minutes, never by an hour.

The lock that keeps two workers from running one job at once lived an hour with no renewal. A
competitor watch cut off by a deploy's restart left its job silently skipped for the rest of that
hour — every sweep looked healthy, the job simply never started. Now the lock is short and the
running job renews it, so a dead job frees its lock within JOB_LOCK_TTL.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_cron_lock_renewed
"""
import asyncio
from unittest import mock

from fullfinity.engine import scheduler
from fullfinity.engine.testing import TestCase


class _Valkey:
    def __init__(self):
        self.expired, self.deleted = [], []

    def expire(self, key, ttl):
        self.expired.append((key, ttl))

    def delete(self, key):
        self.deleted.append(key)


class TestCronLockRenewed(TestCase):
    def test_a_dead_job_frees_its_lock_in_minutes(self):
        self.assertLessEqual(scheduler.JOB_LOCK_TTL, 300)
        self.assertLess(scheduler.JOB_LOCK_RENEW_EVERY * 2, scheduler.JOB_LOCK_TTL)

    async def test_a_running_job_keeps_its_lock_and_releases_it_when_done(self):
        valkey = _Valkey()
        with mock.patch.object(scheduler, "get_valkey", lambda _name: valkey), \
                mock.patch.object(scheduler, "JOB_LOCK_RENEW_EVERY", 0.01):
            keeper = asyncio.create_task(scheduler._keep_lock("cron_job_lock:db:1"))
            await asyncio.sleep(0.05)           # the job runs for a while
            keeper.cancel()
        self.assertGreaterEqual(len(valkey.expired), 2, "the lock was not renewed while the job ran")
        self.assertEqual(valkey.expired[0], ("cron_job_lock:db:1", scheduler.JOB_LOCK_TTL))

    async def test_the_run_releases_its_lock_even_when_the_job_is_gone(self):
        valkey = _Valkey()
        with mock.patch.object(scheduler, "get_valkey", lambda _name: valkey):
            # A database that does not exist: the run fails at once, and must still let go.
            await scheduler._run_single_job("x", 987654321, "Missing", "cron_job_lock:x:987654321")
        self.assertIn("cron_job_lock:x:987654321", valkey.deleted)
