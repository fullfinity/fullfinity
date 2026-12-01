# SPDX-License-Identifier: Apache-2.0
"""The composed public shell is cached PER DATABASE, and a recreated database drops it.

The base template composes from whatever modules are installed, which is a property of the
database — but the cache lived in a process-global dict keyed by identifier alone.

(The header's contributed buttons used to be a second composed block, `navbar_actions`, and this
test warmed the cache through it. They are now per-request descriptors returned by each module's
controller, so there is no composed template to cache and the base template is the one block
left. The caching contract being checked here is unchanged.) One worker serves many databases, so the first one to warm the cache served
its composition to every other one: a tenant running the shop put a cart in the header of a
tenant who had never installed it, visible on the login page (which draws in this same shell).

The second half is drop-and-recreate under the SAME name, where per-database keying alone does
not help — the key is identical, and the durable version counter can't catch it either because
a recreated database's counter restarts below the value live workers hold (`global > local`
never fires). That case is caught by the Postgres oid comparison in
`DatabaseManager._init_connection`, so the shell has to be flushed there too.

Run: ./fullfinity-server -c config.yaml test --module core -k web_template_cache
"""

import os
import re

from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase

_ENGINE_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "engine")
)


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


class TestWebTemplateCacheIsPerDatabase(TestCase):
    async def test_another_databases_composition_is_not_served_to_this_one(self):
        from fullfinity.modules.core.routes import web as web_mod

        web_mod.invalidate_web_template_cache()
        web_mod._composed_block_cache["some_other_tenant_db"] = {
            "web_base_template": "<html>OTHER TENANT SHELL</html>",
        }

        self.assertNotIn(
            "OTHER TENANT SHELL", await web_mod.get_base_template(),
            "the base template composition is shared across databases",
        )

    async def test_invalidating_one_database_leaves_the_others_alone(self):
        from fullfinity.modules.core.routes import web as web_mod

        web_mod.invalidate_web_template_cache()
        await web_mod.get_base_template()
        db_name = env_ctx.get().db_name
        self.assertIn(
            db_name, web_mod._composed_block_cache,
            "the composed shell is not cached under the database name at all",
        )

        web_mod._composed_block_cache["another_db"] = {"web_base_template": "kept"}
        web_mod.invalidate_web_template_cache(db_name)

        self.assertNotIn(db_name, web_mod._composed_block_cache)
        self.assertEqual(
            {"web_base_template": "kept"}, web_mod._composed_block_cache.get("another_db"),
            "invalidating one database threw away every other database's composition",
        )

    def test_a_recreated_database_flushes_the_composed_shell(self):
        """The oid-change branch is the ONLY signal for drop+recreate under one name."""
        source = _read(os.path.join(_ENGINE_DIR, "db.py"))
        branch = re.search(
            r"if prev is not None and prev != oid:(.*?)logger\.info", source, re.S
        )
        self.assertIsNotNone(
            branch, "the database-recreation (oid change) branch is gone from db.py"
        )
        self.assertIn(
            "invalidate_web_template_cache", branch.group(1),
            "a recreated database no longer flushes the composed public shell, so the OLD "
            "database's header outlives it — this is how the shop's cart kept rendering on "
            "the login page of a fresh database that never installed the shop",
        )

    def test_a_cross_worker_rebuild_flushes_the_composed_shell(self):
        """A peer worker's only signal that the installed set moved is the version bump."""
        source = _read(os.path.join(_ENGINE_DIR, "db.py"))
        branch = re.search(
            r"if global_version > local_version:(.*?)Env\._model_cache_versions\[db_name\] = "
            r"global_version",
            source,
            re.S,
        )
        self.assertIsNotNone(
            branch, "the cross-worker cache-version rebuild branch is gone from db.py"
        )
        self.assertIn(
            "invalidate_web_template_cache", branch.group(1),
            "a module install no longer reaches peer workers' composed shell, so a freshly "
            "installed header contribution renders on the one worker that ran the hook and "
            "nowhere else until a restart",
        )
