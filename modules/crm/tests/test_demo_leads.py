# SPDX-License-Identifier: Apache-2.0
"""The demo shows the whole CRM: Use Leads is on, so its lead records have a menu."""
from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import get_param
from fullfinity.engine.testing import TestCase


class TestDemoUsesLeads(TestCase):
    async def test_a_demo_database_offers_the_leads_menu(self):
        if await get_param("demo") != "true":
            self.skipTest("not a demo database")
        self.assertEqual(await get_param("crm_use_leads"), "true")
        self.assertTrue(await get_model("Configuration").get_config("crm_use_leads"))
