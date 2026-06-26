"""Data-survival tests for the schema-change ledger replay (MIGRATION_UPGRADE_DESIGN.md).

Proves the load-bearing guarantee on a real database: a recorded rename **carries data to
the new column and then drops the old one** (no loss, no accumulation), and a delete drops
its column. Exercises Module._apply_schema_change directly with a simulated legacy column,
so it doesn't depend on the committed ledger file.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


async def _demo_complex_hook(env):
    """A complex transform hook, referenced by dotted path in a ledger entry, to prove
    replay actually imports and runs hooks."""
    await env.conn.execute("UPDATE contact SET reference = 'HOOKED' WHERE name = 'ComplexHookTarget'")


class SchemaReplayTest(TestCase):
    async def _table(self):
        return self.env.model_registry["Contact"]["_table_name"]

    async def _replay_with(self, entries):
        """Run the full replay orchestration against an injected ledger (no committed file)."""
        from fullfinity.engine import schema_changes as sc
        original = sc.load_ledger
        sc.load_ledger = lambda: entries
        try:
            await get_model("Module")._replay_schema_changes()
        finally:
            sc.load_ledger = original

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
        await conn.execute(f'ALTER TABLE {table} ADD COLUMN legacy_reference varchar')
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

        await conn.execute(f'ALTER TABLE {table} ADD COLUMN temp_del varchar')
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
        await conn.execute(f'ALTER TABLE {table} ADD COLUMN qty_legacy varchar')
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
        await conn.execute(f'ALTER TABLE {table} ADD COLUMN code_a varchar, ADD COLUMN code_b varchar')
        await conn.execute(f"UPDATE {table} SET code_a = 'SRC-9' WHERE id = $1", cid)

        await remap_column(env, "Contact", "code_b", using="upper(code_a)", where=f"id = {cid}")

        value = await conn.fetchval(f'SELECT code_b FROM {table} WHERE id = $1', cid)
        assert value == "SRC-9", f"remap did not set value: {value!r}"

    async def test_replay_model_rename_carries_table(self):
        """rename_model: ALTER TABLE old RENAME TO new — data follows the table."""
        env = self.env
        conn = env.conn
        Module = get_model("Module")
        await conn.execute("CREATE TABLE rm_old (id serial primary key, v text)")
        await conn.execute("INSERT INTO rm_old (v) VALUES ('keep')")

        await Module._apply_schema_change(
            env, {"action": "rename_model", "from_table": "rm_old", "to_table": "rm_new"}
        )

        old = await conn.fetchrow("SELECT 1 FROM information_schema.tables WHERE table_name = 'rm_old'")
        assert old is None, "old table not renamed away"
        value = await conn.fetchval("SELECT v FROM rm_new")
        assert value == "keep", f"data did not follow the table: {value!r}"

    async def test_replay_model_rename_noop_when_target_exists(self):
        """rename_model is a safe no-op when the new table already exists (fresh install)."""
        env = self.env
        conn = env.conn
        Module = get_model("Module")
        await conn.execute("CREATE TABLE rm_target (id serial primary key, v text)")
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
        await conn.execute("CREATE TABLE dm_tbl (id serial primary key)")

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
        await conn.execute(f'ALTER TABLE {table} ADD COLUMN legacy_e2e varchar')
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

        original_load = sc.load_ledger
        sc.load_ledger = lambda: [entry]
        try:
            await Module._replay_schema_changes()
        finally:
            sc.load_ledger = original_load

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
        await conn.execute(f'ALTER TABLE {table} ADD COLUMN step0 varchar')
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
        await conn.execute(f'ALTER TABLE {table} ADD COLUMN old_parent_id integer')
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
        await conn.execute(f'ALTER TABLE {table} ADD COLUMN gone_rel_id integer')
        await get_model("Module")._apply_schema_change(
            env, {"action": "delete", "model": "Contact", "field": "gone_rel"}
        )
        col = await conn.fetchrow(
            "SELECT 1 FROM information_schema.columns WHERE table_name=$1 AND column_name='gone_rel_id'", table
        )
        assert col is None, "relational delete did not drop the _id column"

    # ---- idempotency & install-scoping ---------------------------------------------------

    async def test_replay_idempotent_second_run_noop(self):
        """DB: replaying again after the mark advanced does nothing (no error, no re-apply)."""
        env = self.env
        conn = env.conn
        table = await self._table()
        await conn.execute(f'UPDATE {table} SET reference = NULL')
        cid = (await get_model("Contact").create(name="Idem")).id
        await conn.execute(f'ALTER TABLE {table} ADD COLUMN idem_old varchar')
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
        await conn.execute(f'ALTER TABLE {table} ADD COLUMN scope_old varchar')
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
        await conn.execute("CREATE TABLE dm_parent (id serial primary key)")
        await conn.execute("CREATE TABLE dm_child (id serial primary key, parent_id integer REFERENCES dm_parent(id))")
        await conn.execute("SAVEPOINT before_delete_model")
        raised = False
        try:
            await get_model("Module")._apply_schema_change(env, {"action": "delete_model", "table": "dm_parent"})
        except Exception:
            raised = True
            await conn.execute("ROLLBACK TO SAVEPOINT before_delete_model")
        assert raised, "delete_model should fail loud when another table references it"

    # ---- gate detection (pure) -----------------------------------------------------------

    def test_replay_gate_detects_field_changes(self):
        """Pure: diff_surface flags removal, type change, related_model change, length shrink; allows adds."""
        from fullfinity.engine.schema_baseline import diff_surface
        base = {"M": {
            "keep": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "gone": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "retyped": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "shrunk": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "relinked": {"type": "ManyToOne", "related_model": "A", "max_length": None, "module": "core"},
            "__table__": "m", "__module__": "core",
        }}
        cur = {"M": {
            "keep": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "retyped": {"type": "Integer", "related_model": None, "max_length": None, "module": "core"},
            "shrunk": {"type": "Char", "related_model": None, "max_length": 100, "module": "core"},
            "relinked": {"type": "ManyToOne", "related_model": "B", "max_length": None, "module": "core"},
            "added": {"type": "Char", "related_model": None, "max_length": 255, "module": "core"},
            "__table__": "m", "__module__": "core",
        }}
        d = diff_surface(base, cur)
        assert "M.gone" in d["removed"], d
        retyped_fields = [r.split(":")[0] for r in d["retyped"]]
        assert {"M.retyped", "M.shrunk", "M.relinked"} <= set(retyped_fields), d
        assert not any("added" in r for r in d["removed"] + d["retyped"]), "addition wrongly flagged"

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
