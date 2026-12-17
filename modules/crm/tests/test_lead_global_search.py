# SPDX-License-Identifier: Apache-2.0
"""Leads are found by the app launcher's search — by a user who may read them, and only by one.

Access is ASKED before the search runs (`global_search_models`): a model the user may not read
is left out, never searched and its refusal swallowed (which is how a broken search used to
look like "No results found").

Run with:
    ./fullfinity-server -c config.yaml test --module crm -k lead_global_search
"""

from fullfinity.engine.base import *
from fullfinity.engine.api.api import global_search_models, global_search_results
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class TestLeadGlobalSearch(TestCase):
    async def setUp(self):
        self.lead = await get_model("CrmLead").create(name="Quillfeather Atrium Fit-Out")

    async def test_a_sales_manager_finds_a_lead_by_name(self):
        async with self.act_as_role("sales_manager_group"):
            results = await global_search_results("quillfeather")
        self.assertEqual([r["id"] for r in results["CrmLead"]["records"]], [self.lead.id])
        self.assertEqual(results["CrmLead"]["label"], "Lead")

    async def test_a_user_who_may_not_read_leads_is_not_searched_for_them(self):
        async with self.act_as_role():
            names = {m.__name__ for m in await global_search_models(env_ctx.get())}
            results = await global_search_results("quillfeather")
        self.assertNotIn("CrmLead", names)
        self.assertNotIn("CrmLead", results)
