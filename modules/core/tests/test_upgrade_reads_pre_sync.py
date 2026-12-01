# SPDX-License-Identifier: Apache-2.0
"""A module operation's FIRST read must survive a database that predates a declared field.

Adding a field to `User` or `Group` used to make `-u all` impossible on every existing
database. The upgrade's first ORM read — `_acting_as_system_user()` resolving the System
user out of `sysuser` — ran before the schema-tolerance window opened, so its SELECT named
a column the database didn't have yet. Postgres aborts the whole transaction on that, and
the error that reached the operator was the NEXT statement's `InFailedSQLTransactionError`,
pointing at `update_module_list -> ModuleCategory.filter()` — an innocent bystander. The
originating error existed only in the Postgres server log.

The tests below simulate a pre-field database exactly: drop the column, and drop the field
from the stored registry snapshot. The code model still declares it — which is what "the
database was created before this field existed" means.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.env import Env
from fullfinity.engine.testing import TestCase


class UpgradeReadsPreSyncTest(TestCase):
    async def _drop_declared_column(self, table, column):
        """Take a live database back to before `column` was declared.

        `execute_ddl` rather than the raw connection: dropping a column moves the table's
        shape, and a cached prepared plan built against the old shape would take out an
        unrelated later test.
        """
        await self.execute_ddl(f"ALTER TABLE {table} DROP COLUMN IF EXISTS {column}")

    async def test_module_op_first_read_survives_missing_user_column(self):
        """`update_modules` must not blow up on its own first statement.

        An empty module list is the sharpest possible probe: `update_modules` resolves the
        System user (the read that used to die) and then returns immediately, so this
        exercises the pre-window reads and nothing else.
        """
        await self._drop_declared_column("sysuser", "service_account")

        await get_model("Module").update_modules([])

        # The transaction must still be usable. Before the fix this raised
        # InFailedSQLTransactionError — the symptom every follow-on statement showed.
        self.assertIsNotNone(await get_model("ModuleCategory").filter().first())

    async def test_module_op_first_read_survives_missing_group_column(self):
        """The same guarantee for `Group`, the other core table an upgrade reads early.

        Unlike the `User` case above, no pre-sync read of `sysgroup` was reproducible on the
        upgrade path — a Group field added on its own migrates cleanly either way, because
        the reads that resolve group references (security/data YAML) run after the schema
        sync. This pins the general property rather than a specific past failure: the
        tolerance covers whatever a module operation happens to read first, not a list of
        tables someone remembered to enumerate.
        """
        await self._drop_declared_column("sysgroup", "exclusive")

        await get_model("Module").update_modules([])

        self.assertIsNotNone(await get_model("ModuleCategory").filter().first())

    async def test_reads_of_the_lagging_model_itself_work_in_the_window(self):
        """Not just "doesn't crash": the record must actually read back.

        A missing column is tolerated by selecting what the database has, so the user is
        still returned — just without the not-yet-added field.

        `include_archived` because the seeded system principals are `active: false` — they
        exist to be acted as, never to log in.
        """
        await self._drop_declared_column("sysuser", "service_account")

        with Env.schema_window(self.env.db_name):
            user = (
                await get_model("User")
                .filter(identifier="core_system_user")
                .include_archived()
                .first()
            )

        self.assertIsNotNone(user)
        self.assertEqual(user.identifier, "core_system_user")

    async def test_window_is_closed_again_afterwards(self):
        """A window left open would silently degrade every later read to "columns the DB has".

        That is the failure mode this whole mechanism must not introduce: it would mask a
        genuinely missing column instead of surfacing it, for the life of the worker.
        """
        await get_model("Module").update_modules([])

        self.assertNotIn(self.env.db_name, Env._schema_unstable_dbs)
        self.assertNotIn(self.env.db_name, Env._schema_window_depth)

    async def test_nested_windows_do_not_close_the_outer_one(self):
        """`perform_migration` opens a window inside one an operation already holds."""
        db = self.env.db_name

        with Env.schema_window(db):
            with Env.schema_window(db):
                self.assertIn(db, Env._schema_unstable_dbs)
            # The inner exit must NOT end the operation's tolerance — every read between
            # here and the schema sync still runs against the old schema.
            self.assertIn(db, Env._schema_unstable_dbs)

        self.assertNotIn(db, Env._schema_unstable_dbs)

    async def test_sync_closes_the_window_outright(self):
        """Once the schema is synced there is nothing left to tolerate.

        `perform_migration` closes with `final=True` so post-install/post-update hooks read
        strictly and — the part that matters beyond speed — their writes dispatch
        automations again (a write inside the window skips dispatch).
        """
        db = self.env.db_name

        with Env.schema_window(db):
            with Env.schema_window(db):
                Env.close_schema_window(db, final=True)
                self.assertNotIn(db, Env._schema_unstable_dbs)
            self.assertNotIn(db, Env._schema_unstable_dbs)

        # Unwinding past a final close must not leave the depth counter poisoned.
        self.assertNotIn(db, Env._schema_window_depth)
