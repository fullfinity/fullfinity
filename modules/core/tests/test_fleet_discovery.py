# SPDX-License-Identifier: Apache-2.0
"""`--all-databases` must find every Fullfinity database, and only those — and say what it skipped.

Both directions fail silently. A false NEGATIVE leaves a database on old code under new code: the
sweep skipped Postgres templates, and a demo's golden is a template, so every copy made from it
kept shipping the previous release. A false POSITIVE runs Fullfinity's schema sync inside another
application's database: the old test was a bare `module` table, which nothing reserves.
"""

from fullfinity.engine.api.database import _FULLFINITY_SIGNATURE_SQL, _skip_reason
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class TestFleetDiscovery(TestCase):
    async def test_signature_matches_a_real_install(self):
        # If a signature table is renamed, every database stops matching — and the sweep then
        # reports "not a Fullfinity database" for all of them and upgrades nothing.
        env = env_ctx.get()
        self.assertIs(await env.conn.fetchval(_FULLFINITY_SIGNATURE_SQL), True)

    async def test_signature_rejects_a_bare_module_table(self):
        # What the old probe accepted: an unrelated schema that merely has a `module` table.
        # Point the probe at a scratch schema holding only that table (the probe names its schema
        # in every clause, so swapping the name re-targets all of it).
        env = env_ctx.get()
        await self.execute_ddl("CREATE SCHEMA fleet_probe_other_app")
        try:
            await self.execute_ddl("CREATE TABLE fleet_probe_other_app.module (id int, name text)")
            sql = _FULLFINITY_SIGNATURE_SQL.replace("'public", "'fleet_probe_other_app")
            self.assertNotIn("public", sql)
            self.assertIs(await env.conn.fetchval(sql), False)
        finally:
            await self.execute_ddl("DROP SCHEMA fleet_probe_other_app CASCADE")

    async def test_a_template_we_own_is_a_target(self):
        # The golden case: owned by our role, named like any database. Nothing about being a
        # template may exclude it — `_skip_reason` is not even told.
        self.assertIsNone(_skip_reason("tpl_fullfinity", "fullfinity_demo", "fullfinity_demo"))

    async def test_skip_reasons(self):
        self.assertEqual(_skip_reason("academy", "odoo14_web", "fullfinity_main"), "owned by odoo14_web, not fullfinity_main")
        self.assertEqual(_skip_reason("test_20261007_101500_ab12cd34", "ff", "ff"), "disposable (test/dev_scratch_)")
        self.assertEqual(_skip_reason("dev_scratch_x", "ff", "ff"), "disposable (test/dev_scratch_)")
        self.assertIsNone(_skip_reason("fullfinity_main", "fullfinity_main", "fullfinity_main"))
