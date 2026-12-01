# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The scheduled Amazon sync runs each company's pass as one unit.

A company whose import failed half-way used to leave its half-made work in the job's
transaction, committed with everything else — and a database error there poisoned the
transaction for every company after it. Now a failed pass is rolled back whole and the next
run retries it (the import is idempotent through the order mapping), while the other
companies' orders still arrive.

Run with:
    ./fullfinity-server -c config.yaml test --module integration_amazon -k test_sync_isolates
"""

import uuid
from unittest.mock import patch

from fullfinity.engine.base import as_company, env_ctx, get_model
from fullfinity.engine.testing import TestCase


class TestSyncIsolatesCompanies(TestCase):
    async def test_a_failed_company_leaves_nothing_and_the_others_still_sync(self):
        Integration = get_model("Integration")
        Company = get_model("Company")
        Contact = get_model("Contact")
        currency = await get_model("Currency").filter().first()
        broken = (await Company.create(name=f"Amazon broken {uuid.uuid4().hex[:6]}", currency=currency.id))[0]
        healthy = (await Company.create(name=f"Amazon healthy {uuid.uuid4().hex[:6]}", currency=currency.id))[0]
        for company in (broken, healthy):
            with as_company(company.id):
                integration = await Integration.filter(identifier="integration_amazon").first()
                await integration.update(enabled=True, amazon_sync_stock=False)

        marker = f"half-imported {uuid.uuid4().hex[:8]}"
        synced = []

        async def import_orders(self):
            if env_ctx.get().company_id == broken.id:
                await Contact.create(name=marker)
                raise RuntimeError("the import broke half-way")
            synced.append(env_ctx.get().company_id)
            return 0

        with patch.object(Integration, "_amazon_configured", lambda self: True), \
                patch.object(Integration, "import_orders", import_orders):
            await Integration.sync_amazon()

        self.assertEqual(await Contact.filter(name=marker).count(), 0,
                         "the failed company's half-made import was committed")
        self.assertIn(healthy.id, synced, "one company's failure stopped the others")
        # And the failure is said on the broken company's integration, not only in a log.
        with as_company(broken.id):
            integration = await Integration.filter(identifier="integration_amazon").bypass_cache().first()
            self.assertIn("stopped unexpectedly", integration.amazon_sync_error or "")
        with as_company(healthy.id):
            integration = await Integration.filter(identifier="integration_amazon").bypass_cache().first()
            self.assertFalse(integration.amazon_sync_error)

