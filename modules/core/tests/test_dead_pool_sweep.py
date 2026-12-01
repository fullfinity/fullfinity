# SPDX-License-Identifier: Apache-2.0
"""A worker collects its own pools for databases that have been dropped.

`delete_database` cleans up in the process that RUNS it. Every other worker keeps its pool object
and composed model cache for that database, and nothing will ever request it again — so nothing
triggers their cleanup and it survives until the process restarts. On a host serving ephemeral
databases that is one dead cache per database per worker, without bound.

A sweep rather than a broadcast: a message between workers would only cover deletions the
application performed, while a sweep also collects a database dropped by an operator, a restore,
or a failed clone.
"""
from fullfinity.engine.db import DatabaseManager
from fullfinity.engine.testing import TestCase


class _FakePool:
    def __init__(self):
        self.terminated = False

    def terminate(self):
        self.terminated = True


class TestDeadPoolSweep(TestCase):
    async def test_drops_pools_for_databases_that_are_gone(self):
        manager = DatabaseManager()
        held = dict(manager.pools)
        ghost = _FakePool()
        manager.pools["definitely_not_a_database_1a2b3c"] = ghost
        try:
            removed = await manager.prune_dead_pools()
        finally:
            manager.pools.pop("definitely_not_a_database_1a2b3c", None)
            manager.pools.update(held)

        self.assertEqual(1, removed)
        # Terminated, never closed: close() waits for connections to be released, and a pool whose
        # database is gone can wait forever.
        self.assertTrue(ghost.terminated)

    async def test_keeps_pools_for_databases_that_exist(self):
        # The live test database is in this worker's pools; a sweep must not touch it. Losing a
        # live pool would be far worse than retaining a dead one.
        manager = DatabaseManager()
        live = set(manager.pools)
        self.assertTrue(live, "expected the test database's pool to be held")

        removed = await manager.prune_dead_pools()

        self.assertEqual(0, removed)
        self.assertEqual(live, set(manager.pools))

    async def test_holding_nothing_does_no_work(self):
        # A worker that has served no database must not open an admin connection to find that out.
        manager = DatabaseManager()
        held = dict(manager.pools)
        manager.pools.clear()
        try:
            self.assertEqual(0, await manager.prune_dead_pools())
        finally:
            manager.pools.update(held)
