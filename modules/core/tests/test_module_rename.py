# SPDX-License-Identifier: Apache-2.0
"""A module renamed (or merged) is carried onto the module it became; one gone is refused.

The bug this pins (fullfinity/fullfinity#31): Time Off was renamed from `hr_leave`, and its
ledger carried the tables across — but nothing carried the MODULE. An upgraded database kept
`hr_leave` installed with no code (its app in the switcher, its menus opening screens whose
model was gone) and listed Time Off as a second app. Installed, Time Off would have started
fresh, its ledger stamped as done, so the table renames written for that upgrade never ran and
the leave history stayed in tables nothing read. Nothing raised anywhere.

Three layers, each pinned here:
  * the ledger declares what became of a module (`rename_module` / `retire_module`);
  * a module operation carries a declared rename before it reads which modules are installed,
    and refuses while an installed module has no code (uninstalling it is the way out);
  * `check --only schema` fails on a module that shipped in a release and is gone with neither.
"""

import os
import shutil
import subprocess
import tempfile

import yaml

from fullfinity.engine.base import UserError, elevate, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.schema_baseline import module_removal_violations
from fullfinity.engine.schema_changes import (
    MODULE_ACTIONS, VALID_ACTIONS, module_renames, retired_modules,
)
from fullfinity.engine.testing import TestCase


def _module_dir(root, identifier, ledger=None, name=None):
    path = os.path.join(root, identifier)
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "manifest.yaml"), "w") as fh:
        yaml.safe_dump({"identifier": identifier, "name": name or identifier}, fh)
    if ledger is not None:
        with open(os.path.join(path, "schema_changes.yaml"), "w") as fh:
            yaml.safe_dump({"changes": ledger}, fh)
    return path


class TestLedgerDeclarations(TestCase):
    async def setUp(self):
        await super().setUp()
        self.root = tempfile.mkdtemp(prefix="module_rename_")

    async def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        await super().tearDown()

    def test_module_actions_are_ledger_actions(self):
        self.assertTrue(set(MODULE_ACTIONS) <= set(VALID_ACTIONS))

    def test_renames_and_retirements_are_read_from_the_ledgers(self):
        new = _module_dir(self.root, "time_off", [
            {"id": 1, "module": "time_off", "action": "rename_module", "from": "leave"},
        ])
        core = _module_dir(self.root, "core", [
            {"id": 1, "module": "core", "action": "retire_module", "identifier": "old_pack"},
        ])
        self.assertEqual(module_renames({"time_off": new, "core": core}), {"leave": "time_off"})
        self.assertEqual(retired_modules(core), {"old_pack"})

    def test_two_modules_cannot_both_be_what_one_became(self):
        a = _module_dir(self.root, "a", [{"id": 1, "module": "a", "action": "rename_module", "from": "old"}])
        b = _module_dir(self.root, "b", [{"id": 1, "module": "b", "action": "rename_module", "from": "old"}])
        with self.assertRaises(ValueError):
            module_renames({"a": a, "b": b})

    def test_the_shipped_renames_are_declared(self):
        """The two product modules renamed since v0.1.0 say so — without these entries a database
        from that release keeps the old app installed beside the new one."""
        from fullfinity.engine.schema_baseline import gate_module_universe

        _modules, dirs_by_id = gate_module_universe()
        renames = module_renames(dirs_by_id)
        self.assertEqual(renames.get("hr_leave"), "hr_timeoff")
        self.assertEqual(renames.get("integration_google_calendar"), "integration_google")


class TestReleaseGate(TestCase):
    """`module_removal_violations` against a real git repository with a release tag."""

    async def setUp(self):
        await super().setUp()
        self.repo = tempfile.mkdtemp(prefix="module_gate_")
        self.modules = os.path.join(self.repo, "fullfinity", "modules")
        os.makedirs(self.modules)

        def git(*args):
            subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True,
                           env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})

        git("init", "-q")
        _module_dir(self.modules, "core", [])
        _module_dir(self.modules, "leave", [
            {"id": 1, "module": "leave", "action": "data", "hook": "x:y", "fixture": "f.py"},
        ])
        _module_dir(self.modules, "pack", [])
        git("add", "-A")
        git("commit", "-q", "-m", "release")
        git("tag", "v1.0.0")
        shutil.rmtree(os.path.join(self.modules, "leave"))
        shutil.rmtree(os.path.join(self.modules, "pack"))

    async def tearDown(self):
        shutil.rmtree(self.repo, ignore_errors=True)
        await super().tearDown()

    def _dirs(self, **ledgers):
        dirs = {}
        for identifier, ledger in ledgers.items():
            dirs[identifier] = _module_dir(self.modules, identifier, ledger)
        return dirs

    def test_a_shipped_module_gone_with_nothing_recorded_fails(self):
        dirs = self._dirs(core=[])
        found = module_removal_violations(self.repo, "v1.0.0", dirs)
        self.assertEqual(len(found), 2, found)
        self.assertTrue(any("module leave shipped" in m for m in found))
        self.assertTrue(any("module pack shipped" in m for m in found))

    def test_a_rename_that_keeps_the_ledger_and_a_retirement_pass(self):
        dirs = self._dirs(
            core=[{"id": 1, "module": "core", "action": "retire_module", "identifier": "pack"}],
            time_off=[
                {"id": 1, "module": "leave", "action": "data", "hook": "x:y", "fixture": "f.py"},
                {"id": 2, "module": "time_off", "action": "rename_module", "from": "leave"},
            ],
        )
        self.assertEqual(module_removal_violations(self.repo, "v1.0.0", dirs), [])

    def test_a_rename_that_restarts_the_ledger_fails(self):
        """The carried database keeps the old module's mark, so the ids must be the same entries."""
        dirs = self._dirs(
            core=[{"id": 1, "module": "core", "action": "retire_module", "identifier": "pack"}],
            time_off=[{"id": 1, "module": "time_off", "action": "rename_module", "from": "leave"}],
        )
        found = module_removal_violations(self.repo, "v1.0.0", dirs)
        self.assertEqual(len(found), 1, found)
        self.assertIn("entry id 1", found[0])

    def test_a_rename_from_a_module_still_on_disk_fails(self):
        dirs = self._dirs(
            core=[{"id": 1, "module": "core", "action": "retire_module", "identifier": "pack"}],
            leave=[{"id": 1, "module": "leave", "action": "data", "hook": "x:y", "fixture": "f.py"}],
            time_off=[{"id": 1, "module": "time_off", "action": "rename_module", "from": "leave"}],
        )
        found = module_removal_violations(self.repo, "v1.0.0", dirs)
        self.assertTrue(any("still on disk" in m for m in found), found)


class TestCarryAndRefuse(TestCase):
    """The operation-side half, against this database's own `module` table."""

    async def setUp(self):
        await super().setUp()
        self.root = tempfile.mkdtemp(prefix="module_carry_")

    async def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)
        await super().tearDown()

    async def _fake_installed(self, identifier, name, mark=0):
        """An installed `module` row cloned from core's (every NOT NULL column filled), with a
        managed menu owned by its NAME and a translation owned by its IDENTIFIER."""
        conn = env_ctx.get().conn
        new_id = await conn.fetchval(
            """
            INSERT INTO module SELECT (r).* FROM (
                SELECT jsonb_populate_record(m, jsonb_build_object(
                    'id', (SELECT max(id) + 1 FROM module), 'identifier', $1::text, 'name', $2::text,
                    'path', 'fullfinity/modules/' || $1, 'schema_applied_id', $3::int)) AS r
                FROM module m WHERE identifier = 'core') s
            RETURNING id
            """,
            identifier, name, mark,
        )
        await conn.execute(
            "INSERT INTO uimenu (name, identifier, module, sequence) VALUES ($1, $2, $3, 1)",
            name, f"{identifier}_root_menu", name,
        )
        return new_id

    def _catalog(self, identifier, name, ledger):
        path = _module_dir(self.root, identifier, ledger, name=name)
        return {identifier: {"identifier": identifier, "name": name, "path": path}}

    async def test_a_renamed_module_keeps_its_row_state_and_mark(self):
        conn = env_ctx.get().conn
        Module = get_model("Module")
        row_id = await self._fake_installed("zz_leave", "ZZ Leave", mark=4)
        catalog = self._catalog("zz_time_off", "ZZ Time Off", [
            {"id": 5, "module": "zz_time_off", "action": "rename_module", "from": "zz_leave"},
        ])
        with elevate():
            carried = await Module._carry_module_renames(catalog)
        self.assertEqual(carried, [("zz_leave", "zz_time_off")])
        row = await conn.fetchrow("SELECT identifier, name, state, path, schema_applied_id FROM module WHERE id = $1", row_id)
        self.assertEqual(
            (row["identifier"], row["name"], row["state"], row["schema_applied_id"]),
            ("zz_time_off", "ZZ Time Off", "Installed", 4),
        )
        self.assertEqual(row["path"], catalog["zz_time_off"]["path"])
        # Ownership follows, whichever way a table records it.
        self.assertEqual(
            await conn.fetchval("SELECT module FROM uimenu WHERE identifier = 'zz_leave_root_menu'"), "ZZ Time Off"
        )
        # Idempotent: carried once, there is nothing left to carry.
        with elevate():
            self.assertEqual(await Module._carry_module_renames(catalog), [])

    async def test_a_listing_of_the_new_module_gives_way_to_the_installed_row(self):
        """A module-list refresh may already have listed the new module (not installed)."""
        conn = env_ctx.get().conn
        Module = get_model("Module")
        row_id = await self._fake_installed("zz_leave", "ZZ Leave")
        listing_id = await self._fake_installed("zz_time_off", "ZZ Time Off")
        await conn.execute("UPDATE module SET state = 'Not Installed' WHERE id = $1", listing_id)
        catalog = self._catalog("zz_time_off", "ZZ Time Off", [
            {"id": 1, "module": "zz_time_off", "action": "rename_module", "from": "zz_leave"},
        ])
        with elevate():
            await Module._carry_module_renames(catalog)
        rows = await conn.fetch("SELECT id, state FROM module WHERE identifier IN ('zz_leave', 'zz_time_off')")
        self.assertEqual([(r["id"], r["state"]) for r in rows], [(row_id, "Installed")])

    async def test_a_module_merged_into_an_installed_one_hands_it_its_records(self):
        conn = env_ctx.get().conn
        Module = get_model("Module")
        await self._fake_installed("zz_calendar", "ZZ Calendar")
        google_id = await self._fake_installed("zz_google", "ZZ Google", mark=7)
        catalog = self._catalog("zz_google", "ZZ Google", [
            {"id": 8, "module": "zz_google", "action": "rename_module", "from": "zz_calendar"},
        ])
        with elevate():
            await Module._carry_module_renames(catalog)
        rows = await conn.fetch("SELECT id, schema_applied_id FROM module WHERE identifier IN ('zz_calendar', 'zz_google')")
        self.assertEqual([(r["id"], r["schema_applied_id"]) for r in rows], [(google_id, 7)])
        self.assertEqual(
            await conn.fetchval("SELECT module FROM uimenu WHERE identifier = 'zz_calendar_root_menu'"), "ZZ Google"
        )

    async def test_an_installed_module_with_no_code_is_refused_except_to_uninstall_it(self):
        Module = get_model("Module")
        await self._fake_installed("zz_ghost", "ZZ Ghost")
        from fullfinity.modules.core.models.module import _discover_module_catalog

        catalog = _discover_module_catalog()
        with elevate():
            with self.assertRaises(UserError) as caught:
                await Module._refuse_orphaned_modules(catalog)
            self.assertIn("ZZ Ghost", str(caught.exception))
            await Module._refuse_orphaned_modules(catalog, leaving={"zz_ghost"})  # the way out

    async def test_this_database_has_no_orphan(self):
        """Guard the guard: the refusal must not fire on a healthy install, or every module
        operation in the suite would be refused."""
        from fullfinity.modules.core.models.module import _discover_module_catalog

        with elevate():
            await get_model("Module")._refuse_orphaned_modules(_discover_module_catalog())
