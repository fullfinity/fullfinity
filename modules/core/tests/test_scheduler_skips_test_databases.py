# SPDX-License-Identifier: Apache-2.0
"""The cron worker must not sweep a test run's own database.

`job_runner.py` sweeps every non-template database on the server. An ephemeral database
created by the `test` command is a live database, so the worker found it and ran its cron
jobs — from a different process, against the same tables the tests were working on.
Postgres resolves that competition by killing one side of it:

    DeadlockDetectedError: deadlock detected
    Process 241089 waits for ShareLock on relation 56568272 of database 56564401;
      blocked by process 241753.

Both backends inside the test database, the runner's own on one side. It took out
`SchemaReplayTest` and an `mrp_aps` test in the same run and passed on the next, because
whether it happens depends on where the cron poll lands.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_scheduler_skips
"""

from fullfinity.engine.api.database import is_ephemeral_test_database
from fullfinity.engine.testing import TestCase


class TestEphemeralTestDatabaseIsRecognised(TestCase):
    async def test_the_test_commands_own_naming_matches(self):
        """`<prefix>_YYYYMMDD_HHMMSS_<hex8>` — what the runner actually creates."""
        for name in (
            "test_20260806_132255_f2671fa6",
            "test_20260101_000000_00000000",
            "acme_20260101_120000_deadbeef",  # a custom -db prefix
        ):
            self.assertTrue(is_ephemeral_test_database(name), name)

    async def test_this_very_run_is_recognised(self):
        """The strongest form: the database these tests are running in right now."""
        self.assertTrue(
            is_ephemeral_test_database(self.env.db_name),
            f"the live test database {self.env.db_name!r} is not recognised as ephemeral — "
            "the cron worker would sweep it and deadlock against the run",
        )

    async def test_a_real_database_is_not_matched(self):
        """A false positive here silently stops a customer's cron jobs, which is far
        worse than the deadlock this guards against."""
        for name in (
            "fullfinity",
            "test",
            "prod_2026",
            "customer_db",
            "acme_20260101_120000_notahex",
            "",
        ):
            self.assertFalse(is_ephemeral_test_database(name), name)

    async def test_the_scheduler_filters_them_out(self):
        """The sweep itself, not just the predicate."""
        import inspect

        from fullfinity.engine import scheduler

        source = inspect.getsource(scheduler)
        self.assertIn(
            "is_ephemeral_test_database", source,
            "the cron sweep no longer excludes ephemeral test databases",
        )


class TestTheSweepFollowsDbFilter(TestCase):
    """A server pinned to one database runs that database's jobs, not every database's.

    Several servers on one host, each with its own DB_FILTER, used to all sweep every database
    the role owned — a connection pool per database per server — until Postgres ran out of
    connection slots.
    """

    def _db_filter(self, value):
        from fullfinity.engine import config

        missing = object()
        original = config.GLOBAL_CONFIG.get("DB_FILTER", missing)
        config.GLOBAL_CONFIG["DB_FILTER"] = value

        def restore():
            if original is missing:
                config.GLOBAL_CONFIG.pop("DB_FILTER", None)
            else:
                config.GLOBAL_CONFIG["DB_FILTER"] = original

        self.addCleanup(restore)

    async def test_a_pinned_server_sweeps_only_its_database(self):
        from fullfinity.engine.scheduler import scheduled_databases

        self._db_filter("^acme$")
        self.assertEqual(scheduled_databases(["acme", "globex", "acme_staging"]), {"acme"})

    async def test_no_filter_sweeps_every_owned_database(self):
        from fullfinity.engine.scheduler import scheduled_databases

        for value in (None, "", "None"):
            self._db_filter(value)
            self.assertEqual(scheduled_databases(["acme", "globex"]), {"acme", "globex"}, value)

    async def test_a_host_filter_cannot_narrow_the_sweep(self):
        """`^%s$` picks a tenant per REQUEST; with no request, every tenant's jobs still run."""
        from fullfinity.engine.scheduler import scheduled_databases

        self._db_filter("^%s$")
        self.assertEqual(scheduled_databases(["acme", "globex"]), {"acme", "globex"})

    async def test_test_databases_stay_excluded_under_a_filter(self):
        from fullfinity.engine.scheduler import scheduled_databases

        self._db_filter("^test")
        self.assertEqual(scheduled_databases(["test_20260806_132255_f2671fa6", "test"]), {"test"})
