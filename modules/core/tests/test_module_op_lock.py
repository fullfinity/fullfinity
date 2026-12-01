# SPDX-License-Identifier: Apache-2.0
"""The module-operation gate — the advisory lock that keeps an install/update/uninstall
from overlapping a cron job (and vice versa).

The old design split the guard across two stores (a Valkey flag for module->cron, a
CronJob.status column for cron->module), which can never be atomic — a cron could commit
to running in the window between the op setting the flag and reading the status. These
tests pin the single-primitive replacement:

- while a module op holds the EXCLUSIVE lock, a cron's SHARED acquire is denied (it skips)
  and a pg_locks peek reports the op in progress — from an independent connection;
- releasing the lock reopens both;
- acquire() is reentrant (a nested op call shares the outermost lock, doesn't re-take it).

The exclusive lock is taken on a dedicated real connection (as a live op would); the
shared acquire and the peek run on the test's own transaction connection, so this is a
genuine cross-session check, not a same-connection tautology.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import env_ctx
from fullfinity.engine import module_op_lock
from fullfinity.engine.exceptions import UserError


class TestModuleOpLock(TestCase):
    async def _db(self):
        return env_ctx.get().db_name

    async def _conn(self):
        # The test's own transaction connection — a different session from the one acquire()
        # opens, so a shared/exclusive conflict here is real.
        return env_ctx.get().conn

    async def test_modoplock_exclusive_blocks_shared_and_shows_in_peek(self):
        db = await self._db()
        conn = await self._conn()

        # No op running: a cron could take the shared lock, and the peek is clear.
        self.assertFalse(await module_op_lock.in_progress(conn, db))

        newly = await module_op_lock.acquire(db)
        self.addCleanup(lambda: module_op_lock.release(db))
        self.assertTrue(newly)

        # From an independent session: a cron's shared acquire is denied, and the peek
        # sees the op — this is the cron<->op mutual exclusion that used to be racy.
        self.assertFalse(await module_op_lock.acquire_shared_xact(conn, db))
        self.assertTrue(await module_op_lock.in_progress(conn, db))

        await module_op_lock.release(db)

        # Released: the peek is clear again and a shared acquire now succeeds.
        self.assertFalse(await module_op_lock.in_progress(conn, db))
        self.assertTrue(await module_op_lock.acquire_shared_xact(conn, db))

    async def test_modoplock_acquire_is_reentrant(self):
        db = await self._db()

        first = await module_op_lock.acquire(db)
        self.addCleanup(lambda: module_op_lock.release(db))
        self.assertTrue(first)

        # A nested op call sees the db already held and does NOT re-acquire — so only the
        # outermost caller (first==True) owns the release.
        second = await module_op_lock.acquire(db)
        self.assertFalse(second)

        await module_op_lock.release(db)

        # After the outer release, the gate is free to be taken again.
        third = await module_op_lock.acquire(db)
        self.assertTrue(third)
        await module_op_lock.release(db)

    async def test_modoplock_release_of_unheld_is_noop(self):
        # Releasing a db that isn't held must not raise (rollback paths call it defensively).
        await module_op_lock.release("no_such_db_never_held")
