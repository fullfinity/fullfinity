# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Sync Now on ANOTHER integration still reports, with Amazon installed.

`sync_now` is one chain across every installed provider: each override handles its own record
and passes the rest down. Amazon's link awaited the next one and dropped what it returned, so
with Amazon installed every provider after it in the chain — exchange rate sync's
"Updated rates for 1 company." among them — pressed Sync Now and showed nothing at all.

Run with:
    ./fullfinity-server -c config.yaml test --module integration_amazon -k test_sync_now_chain
"""

from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestSyncNowChain(TestCase):
    async def test_a_non_amazon_integration_gets_its_report_back(self):
        Integration = get_model("Integration")
        probe = (await Integration.create(name="Chain probe", cron_sync_method="probe_chain_sync"))[0]

        calls = []

        async def probe_chain_sync(cls):
            calls.append("probe")

        with patch.object(Integration, "probe_chain_sync", classmethod(probe_chain_sync),
                          create=True):
            result = await probe.sync_now()

        self.assertEqual(calls, ["probe"], "Sync Now did not reach the probe's sync method")
        self.assertIsNotNone(result, "Amazon's Sync Now dropped the next provider's report")
        self.assertEqual(result["type"], "notify")
        self.assertEqual(result["title"], "Chain probe")
