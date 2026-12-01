# SPDX-License-Identifier: Apache-2.0
"""
CronJob is a module-managed record: a cron owned by a module (module=<name>) that the
module stops declaring must be pruned, so a renamed/removed cron never keeps firing next
to its replacement. These tests pin that lifecycle on `_cleanup_managed_records`:

- an owned cron the module no longer declares is deleted
- an owned cron the module still declares survives
- a user-created cron (no owning module) is never touched
- ownership is handed off (not deleted) when another module claims a dropped cron
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.modules.core.models import module as module_mod


_OWNER = "__cron_cleanup_test_owner__"
_NEW_OWNER = "__cron_cleanup_test_new_owner__"


class CronCleanupTestBase(TestCase):
    async def setUp(self):
        self.CronJob = get_model("CronJob")
        self.Module = get_model("Module")
        # A real ModelRegistry row to satisfy the (nullable) FK cleanly.
        self.model_ref = await get_model("ModelRegistry").filter().first()

    async def make_cron(self, name, module):
        cron = await self.CronJob.create(
            name=name,
            model=self.model_ref,
            method="cron_noop",
            frequency=1,
            frequency_unit="Minutes",
            module=module,
        )
        self.addCleanup(lambda c=cron: self._safe_delete(c[0].id))
        return cron[0]

    async def _safe_delete(self, cron_id):
        row = await self.CronJob.filter(id=cron_id).first()
        if row:
            await self.CronJob.delete([row])

    async def cleanup_as_owner(self, imported_ids):
        """Run the managed-record cleanup as the owning module."""
        owner = self.Module(name=_OWNER)
        await owner._cleanup_managed_records(self.CronJob, "CronJob", imported_ids)

    async def still_exists(self, cron_id):
        return await self.CronJob.filter(id=cron_id).first() is not None


class TestCronCleanup(CronCleanupTestBase):
    async def test_cron_dropped_owned_is_deleted(self):
        """A cron owned by the module but not re-imported is pruned."""
        cron = await self.make_cron("dropped", _OWNER)
        await self.cleanup_as_owner(imported_ids=[])
        self.assertFalse(await self.still_exists(cron.id))

    async def test_cron_declared_owned_survives(self):
        """A cron owned by the module and still declared (in imported_ids) is kept."""
        cron = await self.make_cron("kept", _OWNER)
        await self.cleanup_as_owner(imported_ids=[cron.id])
        self.assertTrue(await self.still_exists(cron.id))

    async def test_cron_user_created_is_untouched(self):
        """A cron with no owning module (created in the UI) is never pruned."""
        cron = await self.make_cron("user_made", None)
        await self.cleanup_as_owner(imported_ids=[])
        self.assertTrue(await self.still_exists(cron.id))

    async def test_cron_ownership_handoff_instead_of_delete(self):
        """A dropped cron claimed by another module in the same batch is handed off,
        not deleted — ownership transfers to the claiming module."""
        cron = await self.make_cron("relocated", _OWNER)
        db_name = env_ctx.get().db_name
        prior = module_mod._batch_claimed_managed.get(db_name)
        module_mod._batch_claimed_managed[db_name] = {("CronJob", cron.id): _NEW_OWNER}
        self.addCleanup(lambda: module_mod._batch_claimed_managed.__setitem__(db_name, prior)
                        if prior is not None else module_mod._batch_claimed_managed.pop(db_name, None))

        await self.cleanup_as_owner(imported_ids=[])

        self.assertTrue(await self.still_exists(cron.id))
        moved = await self.CronJob.filter(id=cron.id).first()
        self.assertEqual(moved.module, _NEW_OWNER)
