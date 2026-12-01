# SPDX-License-Identifier: Apache-2.0
"""The shared integration sweep reaches every company, and one failure does not sink the rest.

`enabled` is company_scoped and the cron runs with no company of its own, so a single read saw
only the scheduler's company: a provider switched on anywhere else never synced. And a provider
that raised rolled back every other provider's work in the same run.
"""

from unittest.mock import patch

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class CronSyncAllCompaniesTest(TestCase):
    async def test_enabled_in_another_company_is_synced_and_a_failure_is_contained(self):
        Integration = get_model("Integration")
        other = (await get_model("Company").create(name="Cron Sweep B"))[0]
        good = (await Integration.create(name="Sweep good", cron_sync_method="probe_good_sync"))[0]
        bad = (await Integration.create(name="Sweep bad", cron_sync_method="probe_bad_sync"))[0]
        with as_company(other.id):
            await good.update(enabled=True)
            await bad.update(enabled=True)

        calls = []

        async def probe_good_sync(cls):
            calls.append("good")

        async def probe_bad_sync(cls):
            raise RuntimeError("vendor down")

        with patch.object(Integration, "probe_good_sync", classmethod(probe_good_sync), create=True), \
                patch.object(Integration, "probe_bad_sync", classmethod(probe_bad_sync), create=True):
            report = await Integration.cron_sync_all()

        self.assertEqual(calls, ["good"])
        self.assertIn("probe_good_sync", report["ran"])
        self.assertIn("probe_bad_sync", report["failed"])
