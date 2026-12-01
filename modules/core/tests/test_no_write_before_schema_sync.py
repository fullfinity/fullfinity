# SPDX-License-Identifier: Apache-2.0
"""A module operation writes NOTHING before its schema sync — the engine refuses it.

Before the sync the database may lack this release's tables and columns, and Postgres aborts
the whole upgrade transaction on the first statement that names one. Two upgrades shipped
broken that way, each after a green suite (which only ever starts from a fresh install): the
module-list scan saving a new `Module` column, then the integration registry reading the new
`IntegrationKind` table. Each was patched where it broke. The order is now the rule —
DISCOVER (files only), schema sync, APPLY — and a write in the first phase raises whether or
not this release happens to add anything, so the next one fails on the run that introduces
it rather than on a customer's database.

The real-upgrade gate is tests/upgrade_from_previous.py (CI job `upgrade`).

Run: ./fullfinity-server -c config.yaml test --module core -k no_write_before_schema_sync
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.env import Env
from fullfinity.engine.exceptions import InternalError
from fullfinity.engine.models import elevate
from fullfinity.engine.testing import TestCase


class TestNoWriteBeforeSchemaSync(TestCase):
    async def test_create_update_and_delete_are_refused_before_the_sync(self):
        Category = get_model("ContactCategory")
        with elevate():
            existing = (await Category.create(name="Before The Operation"))[0]
            with Env.before_schema_sync(self.env.db_name):
                with self.assertRaises(InternalError):
                    await Category.create(name="Written Too Early")
                with self.assertRaises(InternalError):
                    await existing.update(name="Renamed Too Early")
                with self.assertRaises(InternalError):
                    await existing.delete()
                # Reading is what this phase is for.
                self.assertIsNotNone(await Category.filter(id=existing.id).first())

    async def test_the_sync_allows_writes_again(self):
        Category = get_model("ContactCategory")
        with elevate():
            with Env.before_schema_sync(self.env.db_name):
                Env.schema_synced(self.env.db_name)
                record = await Category.create(name="Written After The Sync")
        self.assertTrue(record[0].id)

    async def test_leaving_the_phase_always_allows_writes(self):
        """A failed operation must not leave the worker refusing every write."""
        Category = get_model("ContactCategory")
        with self.assertRaises(RuntimeError):
            with Env.before_schema_sync(self.env.db_name):
                raise RuntimeError("the operation failed before its sync")
        self.assertFalse(Env.writes_refused_before_sync(self.env.db_name))
        with elevate():
            self.assertTrue((await Category.create(name="After A Failed Operation"))[0].id)

    async def test_a_module_hook_writes_under_its_own_contract(self):
        """`pre_install`/`pre_uninstall` are module code documented to run before the sync."""
        Category = get_model("ContactCategory")
        with elevate():
            with Env.before_schema_sync(self.env.db_name):
                with Env.module_hook(self.env.db_name):
                    record = await Category.create(name="Written By A Pre Hook")
                with self.assertRaises(InternalError):
                    await Category.create(name="Written After The Hook Returned")
        self.assertTrue(record[0].id)

    async def test_an_empty_operation_leaves_writes_allowed(self):
        await get_model("Module").update_modules([])
        self.assertFalse(Env.writes_refused_before_sync(self.env.db_name))


class TestDiscoveryReadsFilesOnly(TestCase):
    async def test_the_catalog_is_built_from_manifests(self):
        """DISCOVER answers what the sync needs — which modules exist, where, what they need —
        from the files alone, so it can run before the sync (and with writes refused)."""
        from fullfinity.modules.core.models.module import _discover_module_catalog

        with Env.before_schema_sync(self.env.db_name):
            catalog = _discover_module_catalog()
        self.assertIn("core", catalog)
        self.assertIn("integrations", catalog)
        self.assertIn("core", catalog["integrations"]["dependencies"])
        self.assertTrue(catalog["integrations"]["license"])
