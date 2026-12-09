# SPDX-License-Identifier: Apache-2.0
"""A seeded record's `active` is applied when the record is created, and is the administrator's
after that: a module update keeps the record's other fields current without switching back on a
scheduled job someone switched off (fullfinity/fullfinity#372)."""
import os
import shutil
import tempfile

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestSeededActiveIsTheAdmins(TestCase):
    async def setUp(self):
        self.root = tempfile.mkdtemp(prefix="seeded_active_")
        self.addCleanup(shutil.rmtree, self.root, True)
        with open(os.path.join(self.root, "manifest.yaml"), "w") as handle:
            handle.write("name: Seeded Active Probe\n")
        os.makedirs(os.path.join(self.root, "data"))
        self.module = await get_model("Module").filter(identifier="core").first()
        self.ident = "seeded_active_probe_job"

    async def _import(self, frequency):
        path = os.path.join(self.root, "data", "probe.yaml")
        with open(path, "w") as handle:
            handle.write(
                "- data_type: CronJob\n"
                f"  identifier: {self.ident}\n"
                "  name: Seeded Active Probe\n"
                "  model: AutomationRule\n"
                "  method: cron_process\n"
                f"  frequency: {frequency}\n"
                "  frequency_unit: Minutes\n"
                "  active: true\n"
            )
        await self.module.import_view(path, set(), [])
        return await get_model("CronJob").filter(identifier=self.ident).include_archived().first()

    async def test_an_update_does_not_switch_a_job_back_on(self):
        job = await self._import(frequency=5)
        self.assertTrue(job.active, "created as the file declares it")

        await job.update(active=False)          # an administrator switches it off
        job = await self._import(frequency=10)  # the module is updated

        self.assertFalse(job.active, "the update switched it back on")
        self.assertEqual(job.frequency, 10, "the job's other fields still follow the file")
