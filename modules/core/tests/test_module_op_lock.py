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
- acquire() is reentrant for the transaction that holds it (a nested op call shares the
  outermost lock, doesn't re-take it), and refuses at once — never waits — when the lock could
  never be released (a transaction that runs no settle hooks) or could never be had (another
  transaction in this process holds it);
- a waiting operation names an exclusive holder (another module operation), not only jobs;
- an operation run outside a request, in Env.settled_transaction(), releases its lock when
  that transaction commits or rolls back.

The exclusive lock is taken on a dedicated real connection (as a live op would); the
shared acquire and the peek run on the test's own transaction connection, so this is a
genuine cross-session check, not a same-connection tautology.
"""

import asyncio
import os
from types import SimpleNamespace

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import env_ctx
from fullfinity.engine.env import Env
from fullfinity.engine import module_op_lock
from fullfinity.engine.exceptions import InternalError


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


class TestModuleOpLockNeverWaitsOnItself(TestCase):
    """A hang on the lock used to be silent: an install activated from a script, in a bare
    ``conn.transaction()``, kept the lock on its own connection — the hooks that release it never
    ran — and the next install waited an hour, reporting "none left" because only jobs were
    listed."""

    async def _with_env(self, stand_in):
        token = env_ctx.set(stand_in)
        self.addCleanup(lambda: env_ctx.reset(token))

    async def test_modoplock_refused_in_a_transaction_that_runs_no_settle_hooks(self):
        db = env_ctx.get().db_name
        await self._with_env(SimpleNamespace(settles_hooks=False))
        with self.assertRaises(InternalError) as caught:
            await asyncio.wait_for(module_op_lock.acquire(db), timeout=5)
        self.assertIn("settled_transaction", str(caught.exception))
        self.assertNotIn(db, module_op_lock._held)

    async def test_modoplock_held_for_another_transaction_in_this_process_raises_at_once(self):
        db = env_ctx.get().db_name
        self.assertTrue(await module_op_lock.acquire(db))
        self.addCleanup(lambda: module_op_lock.release(db))

        await self._with_env(SimpleNamespace(settles_hooks=True))
        # Waiting would be waiting on this process itself: it must not block at all.
        with self.assertRaises(InternalError) as caught:
            await asyncio.wait_for(module_op_lock.acquire(db), timeout=5)
        self.assertIn("already holds the module-operation lock", str(caught.exception))

    async def test_modoplock_the_wait_report_names_a_module_operation_holding_it(self):
        db = env_ctx.get().db_name
        self.assertTrue(await module_op_lock.acquire(db))
        self.addCleanup(lambda: module_op_lock.release(db))

        report = await module_op_lock._waiting_report(db)
        self.assertIn("waiting for another module operation", report)
        self.assertIn(f"process {os.getpid()}", report)
        self.assertIn("holding it for", report)
        self.assertNotIn("none left", report)

    async def _outside_a_request(self, fail):
        """An operation's acquire + its deferred release, in Env.settled_transaction() on a
        connection of its own — the way the command line and scripts run one."""
        from fullfinity.modules.core.models.module import _defer_module_op_release

        test_env = env_ctx.get()
        db = test_env.db_name
        pool = await test_env.db_manager.get_pool(db)
        conn = await pool.acquire()
        try:
            env = Env(db_manager=test_env.db_manager, db_name=db, conn=conn)
            token = env_ctx.set(env)
            try:
                async with env.settled_transaction():
                    self.assertTrue(await module_op_lock.acquire(db))
                    _defer_module_op_release(db)
                    self.assertIn(db, module_op_lock._held)
                    if fail:
                        raise RuntimeError("the operation failed")
            finally:
                env_ctx.reset(token)
        finally:
            await pool.release(conn)
        return db

    async def test_modoplock_released_when_a_settled_transaction_commits(self):
        db = await self._outside_a_request(fail=False)
        self.assertNotIn(db, module_op_lock._held)
        self.assertFalse(await module_op_lock.in_progress(env_ctx.get().conn, db))

    async def test_modoplock_released_when_a_settled_transaction_rolls_back(self):
        with self.assertRaises(RuntimeError):
            await self._outside_a_request(fail=True)
        db = env_ctx.get().db_name
        self.assertNotIn(db, module_op_lock._held)
        self.assertFalse(await module_op_lock.in_progress(env_ctx.get().conn, db))
