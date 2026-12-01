# SPDX-License-Identifier: Apache-2.0
"""A write during an upgrade must name only the columns the database actually has.

A database mid-upgrade is BEHIND the code model: the field is declared, its column is not
there yet. `QuerySet.all` has always narrowed its SELECT to the live columns for exactly
this reason — but `create()` never narrowed its INSERT, and the two paths diverging made a
whole class of upgrade impossible.

The failure was real and total. `update_module_list` used to run before the additive migration and
INSERTs a row for each newly-discovered module naming every declared column; on a database
that predated both the new module AND a new column on `Module`, Postgres rejected the
statement and aborted the entire upgrade transaction — `column "auto_install_declined" of
relation "module" does not exist`, pointing at an innocent bystander.

Leaving the column out loses nothing: the additive migration adds it and backfills every
existing row from the field's default, and by then this row is one of them.

`update()` had the same hole twice. `_bulk_persist_stored_calculated_fields` writes stored
computed columns the engine picks itself, so a database predating a NEW stored computed field
aborted its own upgrade the first time anything recomputed one. And the assumption that a
CALLER only ever names pre-existing columns was false too: the module-list scan writes every
manifest-derived field onto existing `Module` rows before the migration runs, so adding
`Module.license` rolled back a real production upgrade (`column "license" of relation "module"
does not exist`). Both UPDATE paths now narrow — `_update_records` and the deferred `flush`.

The engine itself no longer writes before the sync at all (the module list is applied after
it, and a write there raises — see test_no_write_before_schema_sync.py). What still runs in
that phase is a module's own `pre_install`/`pre_uninstall` hook, and this narrowing is what
keeps one of those from aborting an operation on a database a release behind.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.env import Env
from fullfinity.engine.models import elevate
from fullfinity.engine.testing import TestCase


class TestCreateNarrowsToLiveColumns(TestCase):
    async def test_create_omits_a_column_the_database_does_not_have_yet(self):
        """The upgrade case: a declared field whose column has not been added.

        The DDL runs inside the test's savepoint, so the column comes back on rollback.
        """
        Category = get_model("ContactCategory")
        conn = self.env.conn

        with elevate():
            # `execute_ddl`, never `conn.execute` — raw DDL leaves asyncpg's cached
            # prepared plans in place, and the next test to issue the same statement text
            # dies with InvalidCachedStatementError in a completely unrelated file.
            await self.execute_ddl("ALTER TABLE contactcategory DROP COLUMN color")
            try:
                # Outside a schema window nothing is tolerated — the model still declares
                # `color`, so this is the state that used to abort an upgrade.
                with Env.schema_window(self.env.db_name):
                    record = await Category.create(name="Upgrade Probe")
                self.assertTrue(record[0].id, "create did not produce a row")

                surviving = await conn.fetchval(
                    "SELECT name FROM contactcategory WHERE id = $1", record[0].id
                )
                self.assertEqual(surviving, "Upgrade Probe")
            finally:
                Env._migration_live_columns.clear()

    async def test_outside_a_schema_window_nothing_is_narrowed(self):
        """The hot path is untouched: a normal create still writes every declared column."""
        Category = get_model("ContactCategory")
        with elevate():
            record = await Category.create(name="Normal Probe", color="#AEEEEE")
        stored = await self.env.conn.fetchval(
            "SELECT color FROM contactcategory WHERE id = $1", record[0].id
        )
        self.assertEqual(stored, "#AEEEEE", "a normal create dropped a column it should have written")


class TestUpdateNarrowsToLiveColumns(TestCase):
    """The persist path for STORED COMPUTED columns, which the engine names itself."""

    async def test_stored_compute_persist_skips_a_column_not_added_yet(self):
        """Recomputing a stored field whose column is missing must not abort the upgrade.

        `ModelRegistry.label` is computed from `verbose_name`, so writing that triggers the
        persist. Before this was fixed the write raised `UndefinedColumnError` and, in a
        real upgrade, took the entire transaction with it.
        """
        Registry = get_model("ModelRegistry")
        conn = self.env.conn

        with elevate():
            record = await Registry.filter().first()
            self.assertIsNotNone(record, "no ModelRegistry row to exercise")
            original = record.verbose_name

            await self.execute_ddl("ALTER TABLE modelregistry DROP COLUMN label")
            try:
                with Env.schema_window(self.env.db_name):
                    await record.update(verbose_name=f"{original} probe")
                    await get_model("ModelRegistry").flush()
                # The write itself must have landed, minus the absent column.
                stored = await conn.fetchval(
                    "SELECT verbose_name FROM modelregistry WHERE id = $1", record.id
                )
                self.assertEqual(stored, f"{original} probe")
            finally:
                Env._migration_live_columns.clear()

    async def test_stored_computes_still_persist_normally(self):
        """The hot path is untouched: outside a schema window the computed value is written."""
        Registry = get_model("ModelRegistry")
        with elevate():
            record = await Registry.filter().first()
            await record.update(verbose_name="Live Column Probe")
            await get_model("ModelRegistry").flush()
            stored = await self.env.conn.fetchval(
                "SELECT label FROM modelregistry WHERE id = $1", record.id
            )
        self.assertEqual(
            stored, "Live Column Probe",
            "the stored computed label was not persisted on the normal path",
        )


class TestCallerUpdateNarrowsToLiveColumns(TestCase):
    """A field the CALLER names, on an existing row, whose column is not there yet."""

    async def test_update_of_an_existing_row_skips_a_column_not_added_yet(self):
        Category = get_model("ContactCategory")
        conn = self.env.conn
        with elevate():
            record = (await Category.create(name="Before Upgrade"))[0]
            await self.execute_ddl("ALTER TABLE contactcategory DROP COLUMN color")
            try:
                with Env.schema_window(self.env.db_name):
                    # What the module-list scan does to a Module row: names a new field.
                    await record.update(name="During Upgrade", color="#123456")
                    await Category.flush()
                stored = await conn.fetchval(
                    "SELECT name FROM contactcategory WHERE id = $1", record.id)
                self.assertEqual(stored, "During Upgrade")
            finally:
                Env._migration_live_columns.clear()

    async def test_save_after_assignment_skips_a_column_not_added_yet(self):
        """The exact shape that failed: assign attributes, then `save()`."""
        Category = get_model("ContactCategory")
        conn = self.env.conn
        with elevate():
            record = (await Category.create(name="Saved Before"))[0]
            await self.execute_ddl("ALTER TABLE contactcategory DROP COLUMN color")
            try:
                with Env.schema_window(self.env.db_name):
                    record.name = "Saved During"
                    record.color = "#654321"
                    await record.save()
                    await Category.flush()
                stored = await conn.fetchval(
                    "SELECT name FROM contactcategory WHERE id = $1", record.id)
                self.assertEqual(stored, "Saved During")
            finally:
                Env._migration_live_columns.clear()


class TestDdlRefreshesLiveColumns(TestCase):
    """DDL inside an open window must not leave writes naming the old shape.

    The window caches each table's live columns on the first statement that needs them. A
    `complex` hook altering a table mid-upgrade — or any DDL — changed the shape behind that
    cache, and the next write named a column the table no longer had. (It first showed as the
    test above failing only in a full run, where an earlier test had left the window open so
    the cache was filled before its DROP.)
    """

    async def test_a_drop_inside_the_window_is_seen_by_the_next_write(self):
        Category = get_model("ContactCategory")
        conn = self.env.conn
        with elevate():
            try:
                with Env.schema_window(self.env.db_name):
                    # Fills the cache while `color` exists.
                    record = (await Category.create(name="Cached Before", color="#111111"))[0]
                    await self.execute_ddl("ALTER TABLE contactcategory DROP COLUMN color")
                    record.name = "Written After"
                    record.color = "#222222"
                    await record.save()
                    await Category.flush()
                stored = await conn.fetchval(
                    "SELECT name FROM contactcategory WHERE id = $1", record.id)
                self.assertEqual(stored, "Written After")
            finally:
                Env._migration_live_columns.clear()


class TestModuleLicenseBackfill(TestCase):
    """The `data` entry that fills `Module.license` after the upgrade that added it."""

    async def test_blank_licences_are_filled_from_the_directory(self):
        from fullfinity.modules.core.migrations import record_module_licenses

        Module = get_model("Module")
        with elevate():
            core = await Module.filter(identifier="core").first()
            await core.update(license="")
            await record_module_licenses(self.env)
            core = await Module.filter(identifier="core").first()
        self.assertEqual(core.license, "Apache-2.0")

    async def test_a_licence_already_recorded_is_left_alone(self):
        from fullfinity.modules.core.migrations import record_module_licenses

        Module = get_model("Module")
        with elevate():
            core = await Module.filter(identifier="core").first()
            await core.update(license="MIT")
            await record_module_licenses(self.env)
            core = await Module.filter(identifier="core").first()
        self.assertEqual(core.license, "MIT")
