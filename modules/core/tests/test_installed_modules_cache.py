# SPDX-License-Identifier: Apache-2.0
"""What a worker is allowed to REMEMBER about which modules a database has.

Each worker caches this set, and the set is only re-read when it is empty or core-only. So a set
read while the module table is mid-operation — an install or upgrade moves rows through "To
Install"/"To Uninstall" — is a snapshot of a table halfway through changing: real modules are
missing from it. Cached, it is indistinguishable from a settled answer, and that worker then
spends the rest of its life refusing routes belonging to modules that are installed.

What it looked like: a page that rendered, 404'd on refresh, then rendered again — one worker had
composed a complete controller class and its neighbour had not, with nothing wrong in the
database at all.
"""
from fullfinity.engine import module_registry as mr
from fullfinity.engine.testing import TestCase


class TestInstalledModulesCache(TestCase):
    async def setUp(self):
        await super().setUp()
        self._original = dict(mr._installed_modules_cache)
        self.addCleanup(lambda: (mr._installed_modules_cache.clear(),
                                 mr._installed_modules_cache.update(self._original)))

    async def test_a_settled_table_is_cached(self):
        db = self.env.db_name
        mr.clear_installed_modules_cache(db)
        modules = await mr.refresh_installed_modules_cache(db, self.env.conn)

        self.assertIn("core", modules)
        self.assertTrue(mr.has_installed_modules_cache(db))
        self.assertEqual(modules, mr.get_installed_modules(db))

    async def test_a_mid_operation_table_is_used_but_not_cached(self):
        db = self.env.db_name
        mr.clear_installed_modules_cache(db)

        # A module the table says is on its way in. Every other row is untouched, so the set
        # this read produces looks entirely ordinary — which is the whole problem.
        await self.env.conn.execute(
            "UPDATE module SET state = 'To Install' WHERE identifier = "
            "(SELECT identifier FROM module WHERE state = 'Installed' AND identifier <> 'core' "
            "ORDER BY identifier LIMIT 1)"
        )

        modules = await mr.refresh_installed_modules_cache(db, self.env.conn)

        self.assertIn("core", modules, "the caller still gets a usable answer")
        self.assertFalse(
            mr.has_installed_modules_cache(db),
            "a set read while modules were mid-operation was cached — this is the state that "
            "makes one worker permanently disagree with the next",
        )

    async def test_an_unknown_database_is_not_mistaken_for_a_settled_answer(self):
        # get_installed_modules answers {"core"} for a database it knows nothing about, which
        # reads exactly like a real answer for a bare install. Anything that CACHES a decision
        # derived from the set (the composed controller class) has to tell those apart.
        self.assertEqual({"core"}, mr.get_installed_modules("no_such_database"))
        self.assertFalse(mr.has_installed_modules_cache("no_such_database"))

    async def test_a_table_that_cannot_be_read_is_not_reported_as_core_only(self):
        # The failure that made this matter: this set decides whether a module's routes exist,
        # so answering core-only after a failed read tells every user of every module route that
        # their page does not exist — because of one query that did not come back.
        class Unreadable:
            async def fetch(self, *a, **k):
                raise RuntimeError("connection reset")

        mr.clear_installed_modules_cache("some_db")
        self.assertIsNone(await mr.refresh_installed_modules_cache("some_db", Unreadable()))
        self.assertFalse(mr.has_installed_modules_cache("some_db"))
