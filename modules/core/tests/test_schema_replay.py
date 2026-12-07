# SPDX-License-Identifier: Apache-2.0
"""Data-survival tests for the schema-change ledger replay (MIGRATION_UPGRADE_DESIGN.md).

Proves the load-bearing guarantee on a real database: a recorded rename **carries data to
the new column and then drops the old one** (no loss, no accumulation), and a delete drops
its column. Exercises Module._apply_schema_change directly with a simulated legacy column,
so it doesn't depend on the committed ledger file.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.db import quote_identifier


async def _demo_complex_hook(env):
    """A complex transform hook, referenced by dotted path in a ledger entry, to prove
    replay actually imports and runs hooks."""
    await env.conn.execute("UPDATE contact SET reference = 'HOOKED' WHERE name = 'ComplexHookTarget'")


class SchemaReplayTest(TestCase):
    async def _table(self):
        return self.env.model_registry["Contact"]["_table_name"]

    async def _replay_with(self, entries):
        """Run the full replay orchestration against an injected ledger (no committed file).

        Ledgers are now per-module files read via `entries_after(module_dir, mark)`. We
        monkeypatch that to serve the injected entries scoped to the module whose directory
        basename matches `entry["module"]` (so a core entry only replays for core), filtered
        by id > mark — preserving the real per-module, id-clocked semantics without touching
        any on-disk file.
        """
        import os

        from fullfinity.engine import schema_changes as sc
        original_ea, original_mi = sc.entries_after, sc.max_id

        def fake_entries_after(module_dir, applied_id):
            ident = os.path.basename(os.path.normpath(module_dir))
            return sorted(
                (e for e in entries if e.get("module") == ident and e["id"] > applied_id),
                key=lambda e: e["id"],
            )

        sc.entries_after = fake_entries_after
        # Injected ledgers carry ids above the real on-disk ledger's max, so the downgrade
        # guard (which reads the real max_id) would misfire — stub it to a high ceiling.
        sc.max_id = lambda module_dir: 10 ** 9
        try:
            await get_model("Module")._replay_schema_changes()
        finally:
            sc.entries_after, sc.max_id = original_ea, original_mi

    async def _core_mark(self):
        m = await get_model("Module").filter(identifier="core").with_fields(
            "id", "identifier", "schema_applied_id"
        ).first()
        return m.schema_applied_id or 0

    async def test_replay_rename_carries_then_drops(self):
        """rename, target already populated (collision): carry into empty slots, preserve the rest.

        Two contacts: A's `reference` already holds a value, B's is empty with data in the
        legacy column. The carry path must fill B from legacy WITHOUT clobbering A — so a
        wrong in-place rename (which would drop A's value) fails this test.
        """
        env = self.env
        conn = env.conn
        Module = get_model("Module")
        Contact = get_model("Contact")
        table = await self._table()

        a = (await Contact.create(name="KeepRef")).id
        b = (await Contact.create(name="MoveRef")).id
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN legacy_reference varchar')
        await conn.execute(f'UPDATE {table} SET reference = $1 WHERE id = $2', "KEEP-ME", a)
        await conn.execute(f'UPDATE {table} SET legacy_reference = $1 WHERE id = $2', "LEGACY-123", b)

        await Module._apply_schema_change(
            env, {"action": "rename", "model": "Contact", "from": "legacy_reference", "to": "reference"}
        )

        assert await conn.fetchval(f'SELECT reference FROM {table} WHERE id=$1', a) == "KEEP-ME", "carry clobbered existing data"
        assert await conn.fetchval(f'SELECT reference FROM {table} WHERE id=$1', b) == "LEGACY-123", "carry did not fill empty slot"
        gone = await conn.fetchrow(
            "SELECT 1 FROM information_schema.columns WHERE table_name=$1 AND column_name='legacy_reference'", table
        )
        assert gone is None, "old column was not dropped after carry"

    async def test_replay_delete_drops_column(self):
        """delete: the sanctioned column is dropped."""
        env = self.env
        conn = env.conn
        Module = get_model("Module")
        table = await self._table()

        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN temp_del varchar')
        await Module._apply_schema_change(
            env, {"action": "delete", "model": "Contact", "field": "temp_del"}
        )

        gone = await conn.fetchrow(
            "SELECT 1 FROM information_schema.columns WHERE table_name = $1 AND column_name = $2",
            table, "temp_del",
        )
        assert gone is None, "delete did not drop the column"

    async def test_replay_rename_noop_when_source_absent(self):
        """rename is a safe no-op when the old column doesn't exist (fresh install)."""
        env = self.env
        Module = get_model("Module")
        # 'name' exists, 'nonexistent_old' does not — must not raise.
        await Module._apply_schema_change(
            env, {"action": "rename", "model": "Contact", "from": "nonexistent_old", "to": "name"}
        )

    async def test_update_schema_reconciles_stale_table_columns(self):
        """A pre-existing physical table (a leftover from a failed/rolled-back install) whose
        model the metadata treats as 'new' must have its columns reconciled to the model.

        Regression for the install/upgrade crash where `CREATE TABLE IF NOT EXISTS` silently
        skipped a stale table, so a newer column was never added and the next query crashed on
        the missing column (db.py update_schema). The reconcile is additive-only and idempotent.
        """
        from fullfinity.engine.db import DatabaseManager

        env = self.env
        conn = env.conn
        table = await self._table()  # contact

        # Simulate the stale-table divergence: the physical table exists but is missing a
        # column the model defines (as if an older install created it before the field existed).
        await self.execute_ddl(f'ALTER TABLE {table} DROP COLUMN reference')
        assert (
            await conn.fetchrow(
                "SELECT 1 FROM information_schema.columns WHERE table_name=$1 AND column_name='reference'", table
            )
            is None
        ), "precondition: reference column should be gone"

        # Treat Contact as a 'new' model (absent from the source/DB registry) while its table
        # physically exists — exactly the divergence a partial install leaves behind.
        target = dict(env.model_registry)
        source = {k: v for k, v in target.items() if k != "Contact"}

        await DatabaseManager().update_schema(env, source, target)

        assert (
            await conn.fetchrow(
                "SELECT 1 FROM information_schema.columns WHERE table_name=$1 AND column_name='reference'", table
            )
            is not None
        ), "stale table's missing column was not reconciled by update_schema"

    async def test_replay_complex_retype_column(self):
        """complex transform: retype_column changes a column's type AND transforms data."""
        env = self.env
        conn = env.conn
        Contact = get_model("Contact")
        table = await self._table()
        from fullfinity.engine.migration_helpers import retype_column

        # A varchar column holding a numeric string — the kind of thing a type change hits.
        contact = await Contact.create(name="RetypeTest")
        cid = contact.id
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN qty_legacy varchar')
        await conn.execute(f"UPDATE {table} SET qty_legacy = '42' WHERE id = $1", cid)

        # What a complex hook would call:
        await retype_column(env, "Contact", "qty_legacy", "integer", using="NULLIF(qty_legacy, '')::integer")

        value = await conn.fetchval(f'SELECT qty_legacy FROM {table} WHERE id = $1', cid)
        assert value == 42, f"value not transformed: {value!r}"
        dtype = await conn.fetchval(
            "SELECT data_type FROM information_schema.columns WHERE table_name = $1 AND column_name = $2",
            table, "qty_legacy",
        )
        assert dtype == "integer", f"column not retyped: {dtype}"

    async def test_replay_complex_remap_column(self):
        """complex transform: remap_column sets values from a SQL expression (FK/value remap)."""
        env = self.env
        conn = env.conn
        Contact = get_model("Contact")
        table = await self._table()
        from fullfinity.engine.migration_helpers import remap_column

        contact = await Contact.create(name="RemapTest")
        cid = contact.id
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN code_a varchar, ADD COLUMN code_b varchar')
        await conn.execute(f"UPDATE {table} SET code_a = 'SRC-9' WHERE id = $1", cid)

        await remap_column(env, "Contact", "code_b", using="upper(code_a)", where=f"id = {cid}")

        value = await conn.fetchval(f'SELECT code_b FROM {table} WHERE id = $1', cid)
        assert value == "SRC-9", f"remap did not set value: {value!r}"

    async def test_replay_model_rename_carries_table(self):
        """rename_model: ALTER TABLE old RENAME TO new — data follows the table."""
        env = self.env
        conn = env.conn
        Module = get_model("Module")
        await self.execute_ddl("CREATE TABLE rm_old (id serial primary key, v text)")
        await conn.execute("INSERT INTO rm_old (v) VALUES ('keep')")

        await Module._apply_schema_change(
            env, {"action": "rename_model", "from_table": "rm_old", "to_table": "rm_new"}
        )

        old = await conn.fetchrow("SELECT 1 FROM information_schema.tables WHERE table_name = 'rm_old'")
        assert old is None, "old table not renamed away"
        value = await conn.fetchval("SELECT v FROM rm_new")
        assert value == "keep", f"data did not follow the table: {value!r}"

    def test_ledger_order_is_dependencies_first_not_bare_id(self):
        """Pure: ids are per-module clocks — a dependency's entries replay before its dependent's.

        The shape that broke a real upgrade: accounting_budget #3 renamed a field holding ids
        into a table cost_center #6 renames. Sorted by bare id, the budget went first.
        """
        from types import SimpleNamespace

        Module = get_model("Module")
        installed = [
            SimpleNamespace(identifier="accounting_budget", dependencies=["cost_center"]),
            SimpleNamespace(identifier="cost_center", dependencies=[]),
        ]
        entries = [
            {"id": 3, "module": "accounting_budget", "action": "rename"},
            {"id": 4, "module": "cost_center", "action": "rename_model"},
            {"id": 6, "module": "cost_center", "action": "rename_model"},
        ]
        ordered = Module._ledger_ordered(entries, installed)
        self.assertEqual(
            [(e["module"], e["id"]) for e in ordered],
            [("cost_center", 4), ("cost_center", 6), ("accounting_budget", 3)],
        )

    async def test_rename_model_moves_the_table_before_the_sync_creates_it(self):
        """DB: a pending rename_model is applied ahead of the additive sync.

        Left to the replay, the sync first created the new table EMPTY (a renamed model looks
        new to it), and the rename then stood down because its target existed — the rows stayed
        under the old name with nothing raised.
        """
        import os
        from fullfinity.engine import schema_changes as sc

        conn = self.env.conn
        Module = get_model("Module")
        await self.execute_ddl("CREATE TABLE rm_presync_old (id serial primary key, v text)")
        await conn.execute("INSERT INTO rm_presync_old (v) VALUES ('keep')")
        core = await Module.filter(identifier="core").with_fields("id", "schema_applied_id").first()
        entry = {"id": (core.schema_applied_id or 0) + 1, "module": "core", "model": "RmPresync",
                 "action": "rename_model", "from_table": "rm_presync_old", "to_table": "rm_presync_new"}

        original = sc.entries_after
        sc.entries_after = lambda module_dir, applied_id: (
            [entry] if os.path.basename(os.path.normpath(module_dir)) == "core" else []
        )
        try:
            await Module._rename_tables_before_sync()
        finally:
            sc.entries_after = original

        self.assertEqual(await conn.fetchval("SELECT v FROM rm_presync_new"), "keep")
        gone = await conn.fetchrow("SELECT 1 FROM information_schema.tables WHERE table_name = 'rm_presync_old'")
        self.assertIsNone(gone, "the old table was not renamed away before the sync")

    async def test_replay_model_rename_noop_when_target_exists(self):
        """rename_model is a safe no-op when the new table already exists (fresh install)."""
        env = self.env
        conn = env.conn
        Module = get_model("Module")
        await self.execute_ddl("CREATE TABLE rm_target (id serial primary key, v text)")
        await conn.execute("INSERT INTO rm_target (v) VALUES ('fresh')")

        # from-table absent, to-table present — must not raise or clobber the existing table.
        await Module._apply_schema_change(
            env, {"action": "rename_model", "from_table": "rm_absent", "to_table": "rm_target"}
        )
        value = await conn.fetchval("SELECT v FROM rm_target")
        assert value == "fresh", f"no-op clobbered existing table: {value!r}"

    async def test_replay_model_delete_drops_table(self):
        """delete_model: the sanctioned table is dropped."""
        env = self.env
        conn = env.conn
        Module = get_model("Module")
        await self.execute_ddl("CREATE TABLE dm_tbl (id serial primary key)")

        await Module._apply_schema_change(env, {"action": "delete_model", "table": "dm_tbl"})

        gone = await conn.fetchrow("SELECT 1 FROM information_schema.tables WHERE table_name = 'dm_tbl'")
        assert gone is None, "delete_model did not drop the table"

    async def test_replay_orchestration_carries_and_advances_mark(self):
        """End-to-end _replay_schema_changes: install-scoped, carries data, advances the mark.

        Injects a synthetic ledger entry (without touching the committed ledger) and runs
        the full replay orchestration that `-u all` invokes, asserting the data followed
        and the owning module's high-water mark advanced (so it won't re-apply).
        """
        env = self.env
        conn = env.conn
        Module = get_model("Module")
        Contact = get_model("Contact")
        table = await self._table()
        from fullfinity.engine import schema_changes as sc

        contact = await Contact.create(name="ReplayE2E")
        cid = contact.id
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN legacy_e2e varchar')
        await conn.execute(f'UPDATE {table} SET legacy_e2e = $1 WHERE id = $2', "E2E-9", cid)

        core = await (
            Module.filter(identifier="core")
            .with_fields("id", "identifier", "schema_applied_id")
            .first()
        )
        start_mark = core.schema_applied_id or 0
        entry = {
            "id": start_mark + 1, "module": "core", "model": "Contact",
            "action": "rename", "from": "legacy_e2e", "to": "reference",
        }

        import os
        original_ea, original_mi = sc.entries_after, sc.max_id

        def fake_entries_after(module_dir, applied_id):
            ident = os.path.basename(os.path.normpath(module_dir))
            return [entry] if ident == "core" and entry["id"] > applied_id else []

        sc.entries_after = fake_entries_after
        sc.max_id = lambda module_dir: 10 ** 9  # injected id > real ledger max; avoid downgrade guard
        try:
            await Module._replay_schema_changes()
        finally:
            sc.entries_after, sc.max_id = original_ea, original_mi

        carried = await conn.fetchval(f'SELECT reference FROM {table} WHERE id = $1', cid)
        assert carried == "E2E-9", f"replay did not carry data: {carried!r}"
        col = await conn.fetchrow(
            "SELECT 1 FROM information_schema.columns WHERE table_name = $1 AND column_name = $2",
            table, "legacy_e2e",
        )
        assert col is None, "old column not dropped by replay"
        core_after = await (
            Module.filter(identifier="core")
            .with_fields("id", "identifier", "schema_applied_id")
            .first()
        )
        assert (core_after.schema_applied_id or 0) == start_mark + 1, (
            f"mark not advanced: {core_after.schema_applied_id}"
        )

    # ---- chained / multi-version renames (the v1->vN case) -------------------------------

    def test_replay_collapse_rename_chains(self):
        """Pure: a rename chain X->Y->Z collapses to a single X->Z; partials and non-renames kept."""
        Module = get_model("Module")
        pending = [
            {"id": 1, "module": "core", "model": "Contact", "action": "rename", "from": "a", "to": "b"},
            {"id": 2, "module": "core", "model": "Contact", "action": "rename", "from": "b", "to": "c"},
            {"id": 3, "module": "core", "model": "Invoice", "action": "delete", "field": "x"},
            {"id": 4, "module": "core", "model": "Order", "action": "rename", "from": "p", "to": "q"},
        ]
        collapsed = Module._collapse_rename_chains(pending)
        renames = [(e["model"], e["from"], e["to"]) for e in collapsed if e["action"] == "rename"]
        assert ("Contact", "a", "c") in renames, f"chain not collapsed: {renames}"
        assert ("Contact", "a", "b") not in renames and ("Contact", "b", "c") not in renames, "intermediate kept"
        assert ("Order", "p", "q") in renames, "independent rename lost"
        assert any(e["action"] == "delete" for e in collapsed), "non-rename entry dropped"

    async def test_replay_chained_rename_carries_to_final(self):
        """DB: step0->step1->step2->reference replayed together lands data in `reference`.

        The intermediate columns never exist (only the final field is added by the diff);
        the chain must collapse and carry straight from step0 to reference.
        """
        env = self.env
        conn = env.conn
        table = await self._table()
        await conn.execute(f'UPDATE {table} SET reference = NULL')  # empty final target
        cid = (await get_model("Contact").create(name="ChainRename")).id
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN step0 varchar')
        await conn.execute(f'UPDATE {table} SET step0 = $1 WHERE id = $2', "CHAINED", cid)

        m = await self._core_mark()
        await self._replay_with([
            {"id": m + 1, "module": "core", "model": "Contact", "action": "rename", "from": "step0", "to": "step1"},
            {"id": m + 2, "module": "core", "model": "Contact", "action": "rename", "from": "step1", "to": "step2"},
            {"id": m + 3, "module": "core", "model": "Contact", "action": "rename", "from": "step2", "to": "reference"},
        ])

        assert await conn.fetchval(f'SELECT reference FROM {table} WHERE id=$1', cid) == "CHAINED", "chain did not carry to final"
        for col in ("step0", "step1", "step2"):
            gone = await conn.fetchrow(
                "SELECT 1 FROM information_schema.columns WHERE table_name=$1 AND column_name=$2", table, col
            )
            assert gone is None, f"intermediate/old column {col} left behind"

    # ---- relational (ManyToOne) fields use the _id suffix --------------------------------

    async def test_replay_relational_rename(self):
        """DB: renaming a ManyToOne field carries the `<field>_id` column."""
        env = self.env
        conn = env.conn
        Contact = get_model("Contact")
        table = await self._table()
        parent = (await Contact.create(name="ParentC")).id
        child = (await Contact.create(name="ChildC")).id
        # simulate a pre-rename FK column `old_parent_id` holding the link
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN old_parent_id integer')
        await conn.execute(f'UPDATE {table} SET old_parent_id = $1 WHERE id = $2', parent, child)

        # `parent` is a real ManyToOne field on Contact -> suffix _id is applied
        await get_model("Module")._apply_schema_change(
            env, {"action": "rename", "model": "Contact", "from": "old_parent", "to": "parent"}
        )

        assert await conn.fetchval(f'SELECT parent_id FROM {table} WHERE id=$1', child) == parent, "FK rename did not carry _id"
        gone = await conn.fetchrow(
            "SELECT 1 FROM information_schema.columns WHERE table_name=$1 AND column_name='old_parent_id'", table
        )
        assert gone is None, "old FK column not dropped"

    async def test_replay_relational_delete(self):
        """DB: deleting a relational field drops the `_id` column (delete tries both names)."""
        env = self.env
        conn = env.conn
        table = await self._table()
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN gone_rel_id integer')
        await get_model("Module")._apply_schema_change(
            env, {"action": "delete", "model": "Contact", "field": "gone_rel"}
        )
        col = await conn.fetchrow(
            "SELECT 1 FROM information_schema.columns WHERE table_name=$1 AND column_name='gone_rel_id'", table
        )
        assert col is None, "relational delete did not drop the _id column"

    async def test_replay_rename_selection_carries_values(self):
        """DB: rename_selection carries every row on the old choice text to the new value,
        and leaves rows on other choices untouched."""
        env = self.env
        conn = env.conn
        Contact = get_model("Contact")
        table = await self._table()
        a = (await Contact.create(name="SelA")).id
        b = (await Contact.create(name="SelB")).id
        c = (await Contact.create(name="SelC")).id
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN temp_state varchar')
        await conn.execute(
            f'UPDATE {table} SET temp_state = $1 WHERE id = ANY($2::int[])', "Draft", [a, b]
        )
        await conn.execute(f'UPDATE {table} SET temp_state = $1 WHERE id = $2', "Posted", c)

        await get_model("Module")._apply_schema_change(
            env,
            {"action": "rename_selection", "model": "Contact", "field": "temp_state",
             "from": "Draft", "to": "Drafted"},
        )

        assert await conn.fetchval(f'SELECT temp_state FROM {table} WHERE id=$1', a) == "Drafted"
        assert await conn.fetchval(f'SELECT temp_state FROM {table} WHERE id=$1', b) == "Drafted"
        assert await conn.fetchval(f'SELECT temp_state FROM {table} WHERE id=$1', c) == "Posted", \
            "an unrelated choice value was wrongly rewritten"
        await self.execute_ddl(f'ALTER TABLE {table} DROP COLUMN temp_state')

    async def test_replay_clear_selection_nulls_removed_choice(self):
        """DB: clear_selection NULLs rows on the removed choice, leaving other values intact."""
        env = self.env
        conn = env.conn
        Contact = get_model("Contact")
        table = await self._table()
        a = (await Contact.create(name="ClrA")).id
        b = (await Contact.create(name="ClrB")).id
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN temp_state varchar')
        await conn.execute(f'UPDATE {table} SET temp_state = $1 WHERE id = $2', "Legacy", a)
        await conn.execute(f'UPDATE {table} SET temp_state = $1 WHERE id = $2', "Draft", b)

        await get_model("Module")._apply_schema_change(
            env,
            {"action": "clear_selection", "model": "Contact", "field": "temp_state",
             "value": "Legacy"},
        )

        assert await conn.fetchval(f'SELECT temp_state FROM {table} WHERE id=$1', a) is None, \
            "removed choice was not cleared to NULL"
        assert await conn.fetchval(f'SELECT temp_state FROM {table} WHERE id=$1', b) == "Draft", \
            "an unrelated choice value was wrongly cleared"
        await self.execute_ddl(f'ALTER TABLE {table} DROP COLUMN temp_state')

    # ---- idempotency & install-scoping ---------------------------------------------------

    async def test_replay_idempotent_second_run_noop(self):
        """DB: replaying again after the mark advanced does nothing (no error, no re-apply)."""
        env = self.env
        conn = env.conn
        table = await self._table()
        await conn.execute(f'UPDATE {table} SET reference = NULL')
        cid = (await get_model("Contact").create(name="Idem")).id
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN idem_old varchar')
        await conn.execute(f'UPDATE {table} SET idem_old = $1 WHERE id = $2', "ONCE", cid)
        m = await self._core_mark()
        entries = [{"id": m + 1, "module": "core", "model": "Contact", "action": "rename", "from": "idem_old", "to": "reference"}]

        await self._replay_with(entries)            # first run applies + advances mark
        await self._replay_with(entries)            # second run: entries_after(mark) is empty -> no-op

        assert await conn.fetchval(f'SELECT reference FROM {table} WHERE id=$1', cid) == "ONCE", "data wrong after re-run"

    async def test_replay_skips_uninstalled_module(self):
        """DB: a ledger entry whose module isn't installed is skipped (not applied, no error)."""
        env = self.env
        conn = env.conn
        table = await self._table()
        await conn.execute(f'UPDATE {table} SET reference = NULL')
        cid = (await get_model("Contact").create(name="ScopeTest")).id
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN scope_old varchar')
        await conn.execute(f'UPDATE {table} SET scope_old = $1 WHERE id = $2', "SCOPED", cid)
        m = await self._core_mark()
        await self._replay_with([
            {"id": m + 1, "module": "core", "model": "Contact", "action": "rename", "from": "scope_old", "to": "reference"},
            # uninstalled module: would fail (no such table) IF applied — must be skipped
            {"id": m + 2, "module": "ghost_module_xyz", "model": "Ghost", "action": "rename", "from": "a", "to": "b"},
        ])
        assert await conn.fetchval(f'SELECT reference FROM {table} WHERE id=$1', cid) == "SCOPED", "core entry not applied"

    # ---- complex hook invocation via replay ----------------------------------------------

    async def test_replay_complex_hook_invoked(self):
        """DB: a `complex` ledger entry imports and runs its hook (module.path:fn)."""
        env = self.env
        conn = env.conn
        table = await self._table()
        cid = (await get_model("Contact").create(name="ComplexHookTarget")).id
        await get_model("Module")._apply_schema_change(
            env, {"action": "complex", "model": "Contact",
                  "hook": "fullfinity.modules.core.tests.test_schema_replay:_demo_complex_hook"}
        )
        assert await conn.fetchval(f'SELECT reference FROM {table} WHERE id=$1', cid) == "HOOKED", "complex hook not run"

    # ---- delete_model fails loud on a dependent FK ---------------------------------------

    async def test_replay_delete_model_fails_on_dependent_fk(self):
        """DB: delete_model uses plain DROP (no CASCADE) — fails if another table FKs to it."""
        env = self.env
        conn = env.conn
        await self.execute_ddl("CREATE TABLE dm_parent (id serial primary key)")
        await self.execute_ddl("CREATE TABLE dm_child (id serial primary key, parent_id integer REFERENCES dm_parent(id))")
        await conn.execute("SAVEPOINT before_delete_model")
        raised = False
        try:
            await get_model("Module")._apply_schema_change(env, {"action": "delete_model", "table": "dm_parent"})
        except Exception:
            raised = True
            await conn.execute("ROLLBACK TO SAVEPOINT before_delete_model")
        assert raised, "delete_model should fail loud when another table references it"

    async def test_replay_delete_model_cascades_when_child_in_batch(self):
        """DB: deleting a parent before its child in the same batch CASCADEs past the
        child's FK (the child is dropped by its own entry), instead of failing."""
        env = self.env
        conn = env.conn
        Module = get_model("Module")
        await self.execute_ddl("CREATE TABLE dm_p (id serial primary key)")
        await self.execute_ddl("CREATE TABLE dm_c (id serial primary key, parent_id integer REFERENCES dm_p(id))")

        batch = frozenset({"dm_p", "dm_c"})
        # Parent first (as the ledger might order it), then child.
        await Module._apply_schema_change(
            env, {"action": "delete_model", "table": "dm_p"}, delete_model_tables=batch
        )
        await Module._apply_schema_change(
            env, {"action": "delete_model", "table": "dm_c"}, delete_model_tables=batch
        )

        for tbl in ("dm_p", "dm_c"):
            gone = await conn.fetchrow("SELECT 1 FROM information_schema.tables WHERE table_name = $1", tbl)
            assert gone is None, f"{tbl} should have been dropped"

    # ---- a relocated model's table is not the old module's to drop -----------------------

    async def _a_live_table(self, env, conn):
        """A model whose table REALLY EXISTS, not merely one that declares a name.

        Picking `next(...)` off the registry took whichever model sorted first, and a
        registered model is not necessarily an installed one — when the registry order
        shifted this landed on UserProfile, whose table was never created, and the test
        failed on a table that had never been there rather than on the guard it is checking.
        Passing in isolation and failing in the suite is the signature of that bug.
        """
        for name, d in env.model_registry.items():
            if not isinstance(d, dict):
                continue
            table = d.get("_table_name")
            if not table:
                continue
            exists = await conn.fetchrow(
                "SELECT 1 FROM information_schema.tables WHERE table_name = $1", table
            )
            if exists:
                return name, table
        self.skipTest("no installed model with a live table to stand in for the relocated one")

    async def test_replay_delete_model_spares_a_table_a_live_model_owns(self):
        """DB: a model MOVED to another module records delete_model in the module it left,
        while the table stays live under its new owner. Replaying that entry must not drop it.

        This shipped: LandedCost moved inventory -> landed_cost, and `-u all` then replayed
        inventory's `delete_model landedcost` against the table landed_cost had just built,
        blowing up on its dependents and leaving the registry in pieces. Had nothing
        referenced it, the drop would have succeeded and taken the data instead.
        """
        env = self.env
        conn = env.conn
        Module = get_model("Module")

        # Any real installed model — its table is live, so it stands in for the relocated one.
        live_model, table = await self._a_live_table(env, conn)

        await Module._apply_schema_change(env, {"action": "delete_model", "table": table})

        still_there = await conn.fetchrow(
            "SELECT 1 FROM information_schema.tables WHERE table_name = $1", table
        )
        self.assertIsNotNone(
            still_there, f"delete_model dropped {table}, which live model {live_model} still owns"
        )

    async def test_replay_rename_model_spares_a_table_a_live_model_owns(self):
        """DB: same guard for rename_model — a name a live model holds is not ours to move."""
        env = self.env
        conn = env.conn
        Module = get_model("Module")

        live_model, table = await self._a_live_table(env, conn)

        await Module._apply_schema_change(
            env, {"action": "rename_model", "from_table": table, "to_table": "rm_stolen_name"}
        )

        still_there = await conn.fetchrow(
            "SELECT 1 FROM information_schema.tables WHERE table_name = $1", table
        )
        self.assertIsNotNone(
            still_there, f"rename_model renamed {table} away from live model {live_model}"
        )

    # ---- `data` action: pure data migrations (replaces version-keyed vX_Y.py hooks) -----

    async def test_replay_data_action_invokes_hook(self):
        """DB: a `data` ledger entry imports and runs its hook (no model needed)."""
        env = self.env
        conn = env.conn
        table = await self._table()
        cid = (await get_model("Contact").create(name="ComplexHookTarget")).id  # hook targets this name
        await get_model("Module")._apply_schema_change(
            env, {"action": "data", "hook": "fullfinity.modules.core.tests.test_schema_replay:_demo_complex_hook"}
        )
        assert await conn.fetchval(f'SELECT reference FROM {table} WHERE id=$1', cid) == "HOOKED", "data hook not run"

    async def test_replay_data_company_config_migration(self):
        """DB: the migrated v1_0 pass (CompanyConfig KV -> JSONB) runs correctly as a `data` hook."""
        env = self.env
        conn = env.conn
        from fullfinity.engine.env import Env
        from fullfinity.engine.fields import Char
        from fullfinity.modules.core.migrations import migrate_company_config_to_jsonb

        # A prior test in the suite may have rebuilt the per-DB model cache (reassigning
        # Env._model_caches[db_name]). This long-lived test env's `model_cache` attribute is only
        # rebound in the middleware request path, which tests bypass — so it can point at a
        # superseded Contact class while get_model() (which reads the class-level cache directly)
        # returns the current one. The migration iterates env.model_cache, so re-sync it to the
        # authoritative cache; otherwise the patch below lands on a different object than the
        # migration reads and nothing migrates.
        env.model_cache = Env._model_caches[env.db_name]

        Contact = get_model("Contact")
        table = await self._table()
        # Create the record BEFORE the ALTER (the ORM's cached INSERT plan would otherwise
        # be invalidated by the schema change).
        cid = (await Contact.create(name="CSMig")).id
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN cs_pref jsonb')
        fake = Char(company_scoped=True)
        fake.store = True
        original = dict(getattr(Contact, "_company_scoped_fields", {}))
        Contact._company_scoped_fields = {**original, "cs_pref": fake}
        await self.execute_ddl("CREATE TABLE fk_company_config (id serial primary key, key varchar, value text, company_id integer)")
        await conn.execute(
            "INSERT INTO fk_company_config (key, value, company_id) VALUES ($1, $2, NULL)",
            f"Contact.{cid}.cs_pref", '"hello"',
        )
        try:
            await migrate_company_config_to_jsonb(env)
        finally:
            Contact._company_scoped_fields = original
            await self.execute_ddl("DROP TABLE IF EXISTS fk_company_config")

        value = await conn.fetchval(f"SELECT cs_pref FROM {table} WHERE id=$1", cid)
        assert value and "hello" in str(value), f"KV->JSONB migration failed: {value!r}"

    # ---- gate detection (pure) -----------------------------------------------------------

    def test_replay_gate_detects_field_changes(self):
        """Pure: diff_surface flags removal, type change, related_model change, length shrink;
        allows adds AND a length WIDEN (an in-place VARCHAR grow the additive migration applies)."""
        from fullfinity.engine.schema_baseline import diff_surface
        base = {"M": {
            "keep": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "gone": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "retyped": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "shrunk": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "widened": {"type": "Char", "related_model": None, "max_length": 100, "module": "core"},
            "relinked": {"type": "ManyToOne", "related_model": "A", "max_length": None, "module": "core"},
            "__table__": "m", "__module__": "core",
        }}
        cur = {"M": {
            "keep": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "retyped": {"type": "Integer", "related_model": None, "max_length": None, "module": "core"},
            "shrunk": {"type": "Char", "related_model": None, "max_length": 100, "module": "core"},
            "widened": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "relinked": {"type": "ManyToOne", "related_model": "B", "max_length": None, "module": "core"},
            "added": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "__table__": "m", "__module__": "core",
        }}
        d = diff_surface(base, cur)
        assert "M.gone" in d["removed"], d
        retyped_fields = [r.split(":")[0] for r in d["retyped"]]
        assert {"M.retyped", "M.shrunk", "M.relinked"} <= set(retyped_fields), d
        assert not any("added" in r for r in d["removed"] + d["retyped"]), "addition wrongly flagged"
        assert "M.widened" not in retyped_fields, "a length WIDEN is additive, must not be flagged"

    def test_replay_gate_detects_the_last_field_removed_from_a_foreign_model(self):
        """A module that EXTENDS someone else's model appears in its own partition only
        through the fields it contributes — so removing its LAST field there drops the model
        out of `current` altogether.

        That used to fall between the two checks: absent from `current`, so diff_surface
        skipped it; not owned, so model_diff disregarded it. Nothing reported the removal,
        `resolve` said "nothing to resolve" and ignored an explicit --delete, the column was
        never dropped from any database, and the baseline went on claiming a field that no
        longer existed. It shipped as `PosRegister.loyalty_program`, the single field the
        promotions bridge added to another module's register.
        """
        from fullfinity.engine.schema_baseline import diff_surface, model_diff, owned_models

        base = {
            # Owned by "pos", extended by "pos_promotions" with exactly one field.
            "PosRegister": {"__table__": "posregister", "__module__": "pos",
                            "loyalty_program": {"type": "ManyToOne", "related_model": "LoyaltyProgram",
                                                "max_length": None, "module": "pos_promotions"}},
            # Owned by the extending module, and still present — proof it imported.
            "IssuedCoupon": {"__table__": "issuedcoupon", "__module__": "pos_promotions",
                             "code": {"type": "Char", "related_model": None, "max_length": 50,
                                      "module": "pos_promotions"}},
        }
        cur = {k: v for k, v in base.items() if k != "PosRegister"}

        d = diff_surface(base, cur, module="pos_promotions")
        assert "PosRegister.loyalty_program" in d["removed"], d
        # And it is reported ONCE, as a field — not also as a model the module never owned.
        assert model_diff(owned_models(base, "pos_promotions"),
                          owned_models(cur, "pos_promotions"))["removed"] == [], "not this module's model"

    def test_replay_gate_leaves_an_owned_model_to_the_model_diff(self):
        """A module's OWN vanished model stays a single model-level event, not N field
        removals — otherwise deleting a model would demand a decision per column."""
        from fullfinity.engine.schema_baseline import diff_surface, model_diff, owned_models

        base = {
            "Mine": {"__table__": "mine", "__module__": "acme",
                     "a": {"type": "Char", "related_model": None, "max_length": 10, "module": "acme"}},
            "Other": {"__table__": "other", "__module__": "acme",
                      "b": {"type": "Char", "related_model": None, "max_length": 10, "module": "acme"}},
        }
        cur = {k: v for k, v in base.items() if k != "Mine"}

        assert diff_surface(base, cur, module="acme")["removed"] == [], "owned model must not report fields"
        assert model_diff(owned_models(base, "acme"), owned_models(cur, "acme"))["removed"] == ["Mine"]

    def test_replay_gate_does_not_read_a_failed_import_as_mass_deletion(self):
        """An empty partition means the module did not load, not that every field was
        deleted. Reading it the other way would turn an import error into a demand to record
        deletions across someone else's model."""
        from fullfinity.engine.schema_baseline import diff_surface

        base = {"PosRegister": {"__table__": "posregister", "__module__": "pos",
                                "x": {"type": "Char", "related_model": None, "max_length": 10,
                                      "module": "bridge"}}}
        assert diff_surface(base, {}, module="bridge")["removed"] == []

    def test_replay_gate_sees_a_module_remove_its_only_stored_field(self):
        """The other side of that guard: a module whose ONLY stored field sat on another
        module's model partitions to nothing once it is removed — exactly like a failed
        import — so the gate stayed green and `resolve` said "nothing to resolve". It shipped
        as India's `Product.hsn_code`. Composition knows the module imported (it still
        registered its model classes), and with that the empty partition is a real removal."""
        from fullfinity.engine.schema_baseline import diff_surface, imported_modules

        base = {"Product": {"__table__": "product", "__module__": "product",
                            "hsn_code": {"type": "Char", "related_model": None, "max_length": 8,
                                         "module": "l10n_in_einvoice"}}}
        imported = imported_modules({
            "IndiaDocument": {"module": "l10n_in_einvoice", "inherits": ["FinancialDocument"]},
        })
        self.assertIn("l10n_in_einvoice", imported)
        d = diff_surface(base, {}, module="l10n_in_einvoice", imported="l10n_in_einvoice" in imported)
        self.assertEqual(d["removed"], ["Product.hsn_code"])

    def test_replay_gate_is_unchanged_without_a_module(self):
        """Callers that pass no identifier keep the old both-present-only behaviour."""
        from fullfinity.engine.schema_baseline import diff_surface

        base = {"M": {"__table__": "m", "__module__": "other",
                      "f": {"type": "Char", "related_model": None, "max_length": 10, "module": "me"}}}
        assert diff_surface(base, {"Z": {"__table__": "z", "__module__": "me"}})["removed"] == []

    def test_replay_gate_detects_selection_choice_changes(self):
        """Pure: choice_diff flags a removed/renamed choice; allows adds and reordering, and
        stays silent when the field is unchanged, gone, or no longer a Selection."""
        from fullfinity.engine.schema_baseline import choice_diff

        def sel(*choices):
            return {"type": "Selection", "related_model": None,
                    "max_length": max((len(c) for c in choices), default=0),
                    "module": "core", "choices": list(choices)}

        base = {"M": {
            "state": sel("Draft", "Posted", "Cancelled"),   # will lose "Cancelled" (removal)
            "kind": sel("A", "B"),                           # will gain "C" (additive, free)
            "order": sel("X", "Y", "Z"),                     # reordered only (no diff)
            "phase": sel("Old"),                             # field retyped away from Selection
            "plain": {"type": "Char", "related_model": None, "max_length": 20, "module": "core"},
            "dropped": sel("One", "Two"),                    # whole field removed
            "__table__": "m", "__module__": "core",
        }}
        cur = {"M": {
            "state": sel("Draft", "Posted"),                 # "Cancelled" gone
            "kind": sel("A", "B", "C"),                      # "C" added
            "order": sel("Z", "X", "Y"),                     # same set, reordered
            "phase": {"type": "Char", "related_model": None, "max_length": 3, "module": "core"},
            "plain": {"type": "Char", "related_model": None, "max_length": 20, "module": "core"},
            "__table__": "m", "__module__": "core",
        }}
        diffs = choice_diff(base, cur)
        by_field = {f: removed for _m, f, removed in diffs}
        assert by_field == {"state": ["Cancelled"]}, by_field

    # ---- downgrade guard -----------------------------------------------------------------

    async def test_replay_refuses_downgrade(self):
        """DB mark ahead of the installed module's ledger (older code plugged in) → refuse.

        Sets core's mark above core's real ledger max id, so _replay_schema_changes sees the
        installed code as OLDER than the schema this DB carries and must raise rather than let
        the additive sync silently re-add reshaped-away columns.
        """
        from fullfinity.engine.base import ConfigurationError
        Module = get_model("Module")
        core = await Module.filter(identifier="core").with_fields(
            "id", "identifier", "schema_applied_id"
        ).first()
        original_mark = core.schema_applied_id or 0
        await core.update(schema_applied_id=999_999)

        raised = False
        try:
            await Module._replay_schema_changes()
        except ConfigurationError as e:
            raised = "downgrade" in str(e) and "core" in str(e)
        finally:
            # Restore — tests in this run share the DB; a stuck high mark would trip the
            # downgrade guard for every later replay test.
            await core.update(schema_applied_id=original_mark)
        assert raised, "replay did not refuse a downgrade (mark ahead of ledger)"

    # ---- install-time gate for third-party modules ---------------------------------------

    def _run_tp_gate(self, *, module_path, partition, baseline, ledger=None):
        """Drive _validate_third_party_baselines with stubbed surface/baseline sources."""
        import os
        import types

        from fullfinity.engine import schema_baseline as sb
        from fullfinity.engine import schema_changes as sc

        Module = get_model("Module")
        env = types.SimpleNamespace(
            _composition_module_models={}, _composition_load_order={}, model_registry={}
        )
        installed = [types.SimpleNamespace(identifier="acme_addon", path=module_path, dependencies=["core"])]
        saved = (sb.compute_field_modules, sb.extract_surface, sb.partition_surface,
                 sb.load_baseline, sc.load_ledger)
        sb.compute_field_modules = lambda *a, **k: {}
        sb.extract_surface = lambda *a, **k: {}
        sb.partition_surface = lambda *a, **k: {"acme_addon": partition}
        sb.load_baseline = lambda module_dir: baseline
        sc.load_ledger = lambda module_dir: (ledger or [])
        try:
            Module._validate_third_party_baselines(env, installed)
        finally:
            (sb.compute_field_modules, sb.extract_surface, sb.partition_surface,
             sb.load_baseline, sc.load_ledger) = saved

    def test_tp_gate_blocks_unsanctioned_field_removal(self):
        """A third-party module whose code dropped an owned field its baseline still has → block."""
        import os
        baseline = {"AcmeModel": {"keep": {"type": "Char", "module": "acme_addon"},
                                  "gone": {"type": "Char", "module": "acme_addon"},
                                  "__table__": "acme_model", "__module__": "acme_addon"}}
        current = {"AcmeModel": {"keep": {"type": "Char", "module": "acme_addon"},
                                 "__table__": "acme_model", "__module__": "acme_addon"}}
        raised = False
        try:
            self._run_tp_gate(module_path="/tmp/acme_addons/acme_addon", partition=current, baseline=baseline)
        except Exception as e:
            raised = "gone" in str(e) and "acme_addon" in str(e)
        assert raised, "gate did not block an unsanctioned third-party field removal"

    def test_tp_gate_blocks_missing_baseline_with_surface(self):
        """A third-party module that ships a stored surface but no baseline → block (silent absence)."""
        current = {"AcmeModel": {"f": {"type": "Char", "module": "acme_addon"},
                                 "__table__": "acme_model", "__module__": "acme_addon"}}
        raised = False
        try:
            self._run_tp_gate(module_path="/tmp/acme_addons/acme_addon", partition=current, baseline=None)
        except Exception as e:
            raised = "no schema_baseline.json" in str(e)
        assert raised, "gate did not block a baseline-less third-party module with a surface"

    def test_tp_gate_allows_clean_module(self):
        """A third-party module whose code matches its baseline → no error."""
        surface = {"AcmeModel": {"f": {"type": "Char", "module": "acme_addon"},
                                 "__table__": "acme_model", "__module__": "acme_addon"}}
        self._run_tp_gate(module_path="/tmp/acme_addons/acme_addon", partition=surface, baseline=surface)
        # no exception == pass

    def test_tp_gate_ignores_first_party_module(self):
        """A module UNDER PRODUCT_ROOTS is never gated here (CI covers it) — even if divergent."""
        from fullfinity.engine.schema_baseline import PRODUCT_ROOTS
        import os
        baseline = {"M": {"gone": {"type": "Char", "module": "acme_addon"},
                          "__table__": "m", "__module__": "acme_addon"}}
        current = {"M": {"__table__": "m", "__module__": "acme_addon"}}
        # path inside the first product root → must be skipped despite the divergence
        fp_path = os.path.join(PRODUCT_ROOTS[0], "acme_addon")
        self._run_tp_gate(module_path=fp_path, partition=current, baseline=baseline)  # must not raise

    def test_replay_gate_model_diff(self):
        """Pure: model_diff flags removed models and table renames; ignores additions & module-only."""
        from fullfinity.engine.schema_baseline import model_diff
        base = {
            "Kept": {"f": {"type": "Char", "module": "a"}, "__table__": "kept", "__module__": "a"},
            "Removed": {"f": {"type": "Char", "module": "a"}, "__table__": "removed", "__module__": "a"},
            "Retabled": {"f": {"type": "Char", "module": "a"}, "__table__": "old_t", "__module__": "a"},
        }
        cur = {
            "Kept": {"f": {"type": "Char", "module": "b"}, "__table__": "kept", "__module__": "b"},  # module-only change
            "Retabled": {"f": {"type": "Char", "module": "a"}, "__table__": "new_t", "__module__": "a"},
            "Added": {"f": {"type": "Char", "module": "a"}, "__table__": "added", "__module__": "a"},
        }
        d = model_diff(base, cur)
        assert d["removed"] == ["Removed"], d
        assert ("Retabled", "old_t", "new_t") in d["table_renamed"], d
        assert all(m != "Added" for m in d["removed"]), "added model wrongly flagged"
        assert all(t[0] != "Kept" for t in d["table_renamed"]), "module-only change wrongly flagged as table rename"

    async def test_replay_followers_migration_carries_to_m2m(self):
        """data hook (ledger id 2): legacy generic `followers` rows are carried into the
        per-model navigable `followers` M2M, idempotently and without loss."""
        from fullfinity.modules.core.migrations import migrate_followers_to_m2m

        Contact = get_model("Contact")
        Message = get_model("Message")
        conn = self.env.conn
        doc = await Contact.create(name="MigDoc")
        fol = await Contact.create(name="MigFollower")

        # Simulate a pre-upgrade DB that still has the retired generic `followers` table
        # (the model is gone, so the table only exists on DBs created before the change).
        await self.execute_ddl(
            "CREATE TABLE IF NOT EXISTS followers "
            "(id serial PRIMARY KEY, model text, document integer, contact_id integer)"
        )
        try:
            await conn.execute(
                "INSERT INTO followers (model, document, contact_id) VALUES ($1, $2, $3)",
                "Contact", doc.id, fol.id,
            )
            self.assertEqual(await Message.record_followers("Contact", doc.id), [])

            await migrate_followers_to_m2m(self.env)
            resolved = await Message.record_followers("Contact", doc.id)
            self.assertIn(fol.id, {c.id for c in resolved})

            # Idempotent: a second run carries nothing new (no duplicate link).
            await migrate_followers_to_m2m(self.env)
            again = await Message.record_followers("Contact", doc.id)
            self.assertEqual(len([c for c in again if c.id == fol.id]), 1)
        finally:
            await self.execute_ddl("DROP TABLE IF EXISTS followers")

    async def test_replay_contact_type_splits_into_kind_and_purpose(self):
        """complex hook: the retired five-member `Contact.type` enum is carried onto the two
        axes it was conflating — entity_type (what the row IS) and is_billing/is_shipping/
        saved (what an address is USED FOR) — then the column is dropped."""
        from fullfinity.modules.core.migrations import split_contact_type_into_kind_and_purpose

        Contact = get_model("Contact")
        conn = self.env.conn

        parent = await Contact.create(name="TypeSplit Co", entity_type="Company", is_customer=True)
        person = await Contact.create(name="TypeSplit Person", entity_type="Person", parent=parent.id)
        rows = {
            "Invoice Address": await Contact.create(name="TypeSplit Bill", parent=parent.id),
            "Delivery Address": await Contact.create(name="TypeSplit Ship", parent=parent.id),
            "Other Address": await Contact.create(name="TypeSplit OneOff", parent=parent.id),
            "Private Address": await Contact.create(name="TypeSplit Private", parent=parent.id),
        }

        # Simulate a pre-upgrade DB: re-add the retired column and stamp the legacy values.
        await self.execute_ddl('ALTER TABLE "contact" ADD COLUMN IF NOT EXISTS "type" varchar(50)')
        try:
            await conn.execute('UPDATE "contact" SET "type" = \'Contact\' WHERE id IN ($1, $2)',
                               parent.id, person.id)
            for legacy, rec in rows.items():
                # Address rows carried the company's commercial flags before this change;
                # stamp that too so the clearing pass has something to clear.
                await conn.execute(
                    'UPDATE "contact" SET "type" = $1, is_customer = TRUE WHERE id = $2',
                    legacy, rec.id,
                )

            await split_contact_type_into_kind_and_purpose(self.env)

            # Read the ROW, not the ORM's copy of it. The hook is raw SQL (it has to be — it
            # reads a column the model no longer declares), which the ORM cache knows nothing
            # about, so a `Contact.filter(...)` here can still serve the pre-migration values
            # and the assertions would pass or fail on stale data either way.
            async def reread(rec):
                return await conn.fetchrow(
                    'SELECT entity_type, is_billing, is_shipping, saved, is_customer, is_vendor '
                    'FROM "contact" WHERE id = $1',
                    rec.id,
                )

            # Addresses became Address rows carrying the right purpose flags.
            bill = await reread(rows["Invoice Address"])
            self.assertEqual(bill["entity_type"], "Address")
            self.assertTrue(bill["is_billing"])
            self.assertFalse(bill["is_shipping"])
            self.assertTrue(bill["saved"])

            ship = await reread(rows["Delivery Address"])
            self.assertEqual(ship["entity_type"], "Address")
            self.assertTrue(ship["is_shipping"])
            self.assertFalse(ship["is_billing"])
            self.assertTrue(ship["saved"])

            # "Other Address" was checkout's do-not-keep-this-one flag: still a real
            # shipping address the order points at, just out of the address book.
            oneoff = await reread(rows["Other Address"])
            self.assertEqual(oneoff["entity_type"], "Address")
            self.assertTrue(oneoff["is_shipping"])
            self.assertFalse(oneoff["saved"])

            # "Private Address" had no consumers — it becomes a plain Address, no flags.
            priv = await reread(rows["Private Address"])
            self.assertEqual(priv["entity_type"], "Address")
            self.assertFalse(priv["is_billing"])
            self.assertFalse(priv["is_shipping"])

            # An address is not a customer: the mirrored commercial flags are cleared, so
            # is_customer pickers stop offering loading docks.
            for rec in rows.values():
                self.assertFalse((await reread(rec))["is_customer"])

            # "Contact" rows keep the entity_type they already held, flags untouched.
            self.assertEqual((await reread(parent))["entity_type"], "Company")
            self.assertTrue((await reread(parent))["is_customer"])
            self.assertEqual((await reread(person))["entity_type"], "Person")

            # The column is gone, and a second pass is a clean no-op.
            still = await conn.fetchrow(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_name = 'contact' AND column_name = 'type'"
            )
            self.assertIsNone(still)
            await split_contact_type_into_kind_and_purpose(self.env)
            self.assertEqual((await reread(rows["Delivery Address"]))["entity_type"], "Address")
        finally:
            await self.execute_ddl('ALTER TABLE "contact" DROP COLUMN IF EXISTS "type"')

    async def test_widen_translation_key_accepts_strings_over_255_chars(self):
        """The fixture for ledger entry `Translation.key` -> complex.

        The English source text IS the translation key, and 59 shipped strings are longer
        than the old `varchar(255)` (longest 510). Enabling a language whose catalog held
        one failed the entire load — "Translation key: cannot be longer than 255
        characters" — so that language could not be switched on at all.

        Asserts the two things the widening has to deliver: existing values survive
        untouched (it is a widening, so nothing can fail to convert), and a key past the
        old ceiling now stores and reads back whole.
        """
        from fullfinity.modules.core.migrations import widen_translation_key

        env = self.env
        conn = env.conn
        Language = get_model("Language")
        Translation = get_model("Translation")

        language = await Language.filter(code="en").first()
        if not language:
            self.skipTest("no 'en' language seeded to attach a translation to")

        short_key = "Save Changes (retype fixture)"
        existing = await Translation.create(
            language=language.id, key=short_key, source=short_key, value="Guardar"
        )

        await widen_translation_key(env)

        dtype = await conn.fetchval(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name = 'systranslation' AND column_name = 'key'"
        )
        self.assertEqual(dtype, "text", f"column not retyped: {dtype}")

        # Pre-existing rows are carried across unchanged.
        self.assertEqual((await Translation.filter(id=existing[0].id).first()).key, short_key)

        # And the case that used to fail outright.
        long_key = "L" * 400
        created = await Translation.create(
            language=language.id, key=long_key, source=long_key, value="X" * 400
        )
        self.assertEqual(len((await Translation.filter(id=created[0].id).first()).key), 400)

    async def test_widening_char_to_text_happens_in_place_without_a_ledger_entry(self):
        """The additive pass must perform safe widenings itself.

        The allowed-conversions table was written in ORM types ("Char") but consulted with
        SQL types ("VARCHAR(255)"), so every lookup missed and the table was dead code.
        Char -> Text — a no-rewrite widening Postgres does natively — was reported as an
        "unsupported type change" and pushed through `resolve` as a complex migration with
        a hand-written hook, for a change that needs neither.
        """
        from fullfinity.engine.db import _SAFE_INPLACE_TYPE_CHANGES as SAFE

        self.assertIn("Text", SAFE.get("Char", set()), "Char -> Text is not a safe widening")
        self.assertIn("Text", SAFE.get("Selection", set()))
        self.assertIn("BigInt", SAFE.get("Integer", set()))
        self.assertIn("Monetary", SAFE.get("Float", set()), "Float -> Monetary is a safe widening")

        # The narrowings must stay out: each either aborts the upgrade on existing rows or
        # silently loses precision, so they belong in a reviewed `complex` hook.
        # Asserted declaratively rather than by attempting the ALTER: proving it takes a
        # deliberately-failing statement, and DDL on the raw connection leaves stale
        # prepared-statement plans that break unrelated tests later (test_no_raw_ddl_in_tests
        # enforces this). Postgres does NOT truncate on `ALTER ... TYPE varchar(n)` — it
        # raises if any stored value is too long, taking the whole upgrade transaction with
        # it. Deciding what happens to rows that do not fit is a human call, so it belongs
        # in a reviewed `complex` hook, never in the unattended additive pass.
        self.assertNotIn("Char", SAFE.get("Text", set()), "Text -> Char would abort on long rows")
        self.assertNotIn("Integer", SAFE.get("BigInt", set()), "BigInt -> Integer can overflow")
        self.assertNotIn("Integer", SAFE.get("Float", set()), "Float -> Integer rounds silently")
        self.assertNotIn("Float", SAFE.get("Monetary", set()), "Monetary -> Float is not a widening")

    async def test_the_gate_and_the_additive_pass_read_one_table(self):
        """A change the additive pass performs in place is not a retype to the schema gate.

        The two used to answer separately: the pass widened Char -> Text in place while the
        gate still demanded a `resolve` entry for it. Now `_is_retype` consults the table the
        pass reads, so an amount stored as a Float can become Monetary — gaining its
        currency — with no ledger entry, and every other type change still needs one.
        """
        from fullfinity.engine.schema_baseline import _is_retype

        def field(type_, **props):
            return {"type": type_, "related_model": None, "max_length": None, **props}

        self.assertFalse(_is_retype(field("Float"), field("Monetary")))
        self.assertFalse(_is_retype(field("Char", max_length=255), field("Text")))
        self.assertFalse(_is_retype(field("Integer"), field("BigInt")))
        self.assertTrue(_is_retype(field("Monetary"), field("Float")))
        self.assertTrue(_is_retype(field("Float"), field("Integer")))
        self.assertTrue(_is_retype(field("Text"), field("Char", max_length=64)))
        self.assertTrue(_is_retype(field("Char", max_length=64), field("Encrypted", max_length=512)))

    async def test_float_to_monetary_alters_the_column_and_keeps_its_values(self):
        """What the additive pass emits for Float -> Monetary, against a real column: the
        DOUBLE PRECISION becomes NUMERIC and every stored amount reads back as entered."""
        env = self.env
        conn = env.conn
        Contact = get_model("Contact")
        table = await self._table()

        contact = await Contact.create(name="MoneyWidenTest")
        cid = contact.id
        await self.execute_ddl(
            f'ALTER TABLE {table} ADD COLUMN money_probe DOUBLE PRECISION NOT NULL DEFAULT 0'
        )
        await conn.execute(f"UPDATE {table} SET money_probe = 0.1 + 0.2 WHERE id = $1", cid)
        try:
            await self.execute_ddl(f'ALTER TABLE {table} ALTER COLUMN money_probe TYPE NUMERIC')
            dtype = await conn.fetchval(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name = $1 AND column_name = $2", table, "money_probe")
            self.assertEqual(dtype, "numeric")
            self.assertEqual(
                str(await conn.fetchval(f'SELECT money_probe FROM {table} WHERE id = $1', cid)),
                "0.3",
                "the amount must read back as entered, without the double's binary noise",
            )
        finally:
            await self.execute_ddl(f'ALTER TABLE {table} DROP COLUMN IF EXISTS money_probe')

    async def test_char_to_text_alters_the_column_and_keeps_its_data(self):
        """Behavioural proof of the same thing, against a real column."""
        env = self.env
        conn = env.conn
        Contact = get_model("Contact")
        table = await self._table()

        contact = await Contact.create(name="WidenTest")
        cid = contact.id
        await self.execute_ddl(f'ALTER TABLE {table} ADD COLUMN widen_probe varchar(255)')
        await conn.execute(f"UPDATE {table} SET widen_probe = 'keep me' WHERE id = $1", cid)
        try:
            # What the additive pass emits for a Char -> Text field change.
            await self.execute_ddl(f'ALTER TABLE {table} ALTER COLUMN widen_probe TYPE TEXT')

            dtype = await conn.fetchval(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_name = $1 AND column_name = $2", table, "widen_probe")
            self.assertEqual(dtype, "text")
            self.assertEqual(
                await conn.fetchval(f'SELECT widen_probe FROM {table} WHERE id = $1', cid),
                "keep me",
                "a widening lost data — it must be value-preserving",
            )
            # And the thing that made it worth doing in place: no length ceiling left.
            await conn.execute(f"UPDATE {table} SET widen_probe = $2 WHERE id = $1", cid, "L" * 400)
            self.assertEqual(
                await conn.fetchval(f'SELECT length(widen_probe) FROM {table} WHERE id = $1', cid),
                400,
            )
        finally:
            await self.execute_ddl(f'ALTER TABLE {table} DROP COLUMN IF EXISTS widen_probe')


class VarcharNarrowingIsNotAdditiveTest(TestCase):
    """The additive pass alters a VARCHAR in place only when it GROWS.

    A shrink aborts the upgrade transaction if any stored value is longer than the new
    limit, so it belongs to a `complex` ledger hook that says what happens to those values
    (a Char that became a Selection is the everyday case). This branch used to shrink
    unconditionally — contradicting the "only widenings" contract at the top of db.py — so
    the hook ran after the column had already been narrowed under it.
    """

    async def _width(self, table, column):
        return await self.env.conn.fetchval(
            "SELECT character_maximum_length FROM information_schema.columns "
            "WHERE table_name = $1 AND column_name = $2", table, column,
        )

    async def test_shrink_is_left_to_the_ledger_and_widen_is_applied(self):
        import copy
        from fullfinity.engine.db import DatabaseManager

        env = self.env
        table = get_model("Contact")._table_name
        declared = env.model_registry["Contact"]["fields"]["reference"]["max_length"]
        self.assertEqual(await self._width(table, "reference"), declared)

        # A source registry that declares the column WIDER than the model now does: the
        # additive pass sees a shrink and must leave the physical column alone.
        await self.execute_ddl(
            f'ALTER TABLE {quote_identifier(table)} ALTER COLUMN reference TYPE VARCHAR({declared + 100})'
        )
        target = env.model_registry
        source = copy.deepcopy(target)
        source["Contact"]["fields"]["reference"]["max_length"] = declared + 100
        await DatabaseManager().update_schema(env, source, target)
        self.assertEqual(
            await self._width(table, "reference"), declared + 100,
            "the additive pass narrowed a VARCHAR — that is a ledger hook's decision",
        )

        # The inverse — the model grew the column — is applied in place.
        source["Contact"]["fields"]["reference"]["max_length"] = declared + 100
        target = copy.deepcopy(target)
        target["Contact"]["fields"]["reference"]["max_length"] = declared + 200
        await DatabaseManager().update_schema(env, source, target)
        self.assertEqual(await self._width(table, "reference"), declared + 200)
        # Put the column back so later tests in this file see the declared shape.
        await self.execute_ddl(
            f'ALTER TABLE {quote_identifier(table)} ALTER COLUMN reference TYPE VARCHAR({declared})'
        )


class ContactCategoryColorToHexTest(TestCase):
    """`complex`: ContactCategory.color palette INDEX -> the swatch's hex."""

    async def test_index_becomes_hex(self):
        from fullfinity.modules.core.migrations import contact_category_color_to_hex

        async def make():
            return (await get_model("ContactCategory").create(name="Replay"))[0]
        await self.assert_palette_index_hook(contact_category_color_to_hex, "ContactCategory", make)


class WorkScheduleTimezoneToSelectionTest(TestCase):
    """`complex`: WorkSchedule.timezone free text -> the timezone Selection."""

    async def test_typed_zone_becomes_its_choice_and_junk_becomes_utc(self):
        from fullfinity.modules.core.migrations import work_schedule_timezone_to_selection

        async def make():
            return (await get_model("WorkSchedule").create(name="Replay"))[0]
        await self.assert_narrow_to_selection_hook(
            work_schedule_timezone_to_selection, "WorkSchedule", "timezone", make,
            legacy="America/New_York", expected="America/New York",
            fallback_legacy="Somewhere/Nowhere", fallback_expected="UTC",
        )
