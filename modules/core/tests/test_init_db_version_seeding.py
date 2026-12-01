# SPDX-License-Identifier: Apache-2.0
"""`init_db` may only claim a cache version for a cache it actually BUILT.

A worker rebuilds its composed model registry when the durable version in the database
(`params`) runs ahead of the copy it holds — that comparison, in `DatabaseManager.transaction`,
is the ONLY thing that tells it a peer installed, upgraded or uninstalled a module.

`init_db` seeds that local copy so a freshly-booted worker doesn't redundantly rebuild the
registry `init_caches()` just composed. But `init_caches()` POPULATES; it does not refresh —
on a worker whose caches are already populated it is a no-op. And init_db is re-entered
exactly there: a request that waited on a module operation drops `initialized_orms` (and
zeroes the local version) to force a rebuild, so init_db runs again over caches still holding
the PRE-operation classes.

Seeding unconditionally latched that staleness — local == global, so the version sync never
fired again and the worker kept composing an uninstalled module's `__inherit__` fields into
the model it extended, SELECTing a column the uninstall had dropped
(`column sysuser.microsoft_access_token does not exist`) for the life of the process. Only a
server restart cleared it.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k InitDbVersionSeeding
"""

from fullfinity.engine.testing import TestCase


class TestInitDbVersionSeeding(TestCase):
    async def test_init_caches_reports_that_it_built_nothing(self):
        """On a populated worker `init_caches()` composes nothing — and says so.

        The report is what the seeding decision keys on, so a silent `None` (or a claim of
        work it skipped) is the bug one layer down.
        """
        built = await self.env.init_caches()

        self.assertEqual(
            built,
            {"models": False, "user_registry": False},
            "init_caches() claimed to have composed caches that were already populated — "
            "init_db seeds cache versions off this report, and a false claim latches a "
            "stale registry until the process restarts",
        )

    async def test_reinit_does_not_claim_versions_it_did_not_build(self):
        """Re-entering `init_db` with populated caches must leave the local versions alone.

        The local values are set to a sentinel that cannot equal the database's, so the
        assertion holds whatever this database's counters happen to read: any unconditional
        seeding overwrites the sentinel.
        """
        from fullfinity.engine.cache_version import read_versions
        from fullfinity.engine.env import Env

        db = self.env.db_name
        global_model, global_user, global_automation, _ui = await read_versions(self.env.conn, db)

        previous = (
            Env._model_cache_versions.get(db, 0),
            Env._user_registry_versions.get(db, 0),
            Env._automation_registry_versions.get(db, 0),
        )
        sentinels = (global_model + 7, global_user + 7, global_automation + 7)
        Env._model_cache_versions[db] = sentinels[0]
        Env._user_registry_versions[db] = sentinels[1]
        Env._automation_registry_versions[db] = sentinels[2]

        try:
            # The real thing: pools are already up, so this is the exact re-entry a request
            # takes after waiting on a module operation.
            await self.env.db_manager.init_db(db)

            self.assertEqual(
                Env._model_cache_versions[db],
                sentinels[0],
                "init_db claimed the model-cache version without composing the registry — "
                "local == global means the per-transaction version sync never fires again, "
                "so this worker serves the pre-uninstall model classes until it restarts",
            )
            self.assertEqual(
                Env._user_registry_versions[db],
                sentinels[1],
                "init_db claimed the user-registry version without building the access "
                "registry — permission changes would stop reaching this worker",
            )
            self.assertEqual(
                Env._automation_registry_versions[db],
                sentinels[2],
                "init_db claimed the automation-index version, but nothing here builds that "
                "index — its only builder is the version-gated rebuild in transaction(), so "
                "claiming it leaves the index empty and every automation rule silently dead",
            )
        finally:
            (
                Env._model_cache_versions[db],
                Env._user_registry_versions[db],
                Env._automation_registry_versions[db],
            ) = previous
