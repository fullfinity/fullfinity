# SPDX-License-Identifier: Apache-2.0
"""Guard: a Selection choice that stops being offered does not strand the rows holding it.

A Selection's composed choice set can SHRINK three ways — a module contributing choices is
uninstalled, a base declaration is edited in code, or (historically) a module narrowed
someone else's field. Every one of them leaves rows holding a value the field no longer
declares, and the next write of that field fails validation with no legal value the user can
pick instead. That is how a demo sale line ended up permanently unsaveable after the line's
`procurement` choices were narrowed to what base sale_inventory can honour.

The framework reconciles this by diffing OUTCOMES rather than watching events: the composed
choice set is persisted onto the Field registry, and each dump compares the freshly composed
set against it. That catches the code-edit case, which no module-lifecycle hook can see.
"""

import ast
import json
import logging
from contextlib import contextmanager
from pathlib import Path

from fullfinity.engine.context import env_ctx
from fullfinity.engine.model_registry_dump import (
    _distinct_values_sql,
    _read_baseline,
    _ledger_selection_policies,
    _reconcile_orphans,
    _selection_baseline,
    dump_model_registry,
)
from fullfinity.engine.ormcache import invalidate_all_caches
from fullfinity.engine.testing import TestCase


@contextmanager
def _dump_warnings():
    """Collect the WARNING records the registry dump logs inside the block."""
    records = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    log = logging.getLogger("fullfinity.engine.model_registry_dump")
    handler = _Collect(level=logging.WARNING)
    log.addHandler(handler)
    try:
        yield records
    finally:
        log.removeHandler(handler)


class TestSelectionRemoveWithdrawn(TestCase):
    """`_selection_remove` was withdrawn — narrowing another module's field is not offered."""

    async def test_no_module_declares_selection_remove(self):
        root = Path(__file__).resolve().parents[3]  # -> fullfinity/
        offenders = []
        for area in ("modules", "enterprise", "custom"):
            area_dir = root / area
            if not area_dir.exists():
                continue
            for py in area_dir.rglob("*.py"):
                try:
                    tree = ast.parse(py.read_text())
                except (SyntaxError, UnicodeDecodeError):
                    continue
                for node in ast.walk(tree):
                    if not isinstance(node, ast.ClassDef):
                        continue
                    for stmt in node.body:
                        if isinstance(stmt, ast.Assign) and any(
                            isinstance(t, ast.Name) and t.id == "_selection_remove"
                            for t in stmt.targets
                        ):
                            offenders.append(f"{py.relative_to(root)}::{node.name}")
        self.assertEqual(
            offenders,
            [],
            "`_selection_remove` is no longer supported — narrowing a Selection another "
            "module declared strands every row already holding the value. Remove the choice "
            "where the field is declared, or contribute a replacement and migrate the rows "
            f"with a `data` ledger entry. Offenders: {offenders}",
        )


class TestSelectionBaselineShape(TestCase):
    """What gets persisted, and what is deliberately not."""

    async def test_stored_selection_yields_values_and_policies(self):
        baseline = _selection_baseline(
            {
                "type": "Selection",
                "store": True,
                "choices": ["To Stock", "On Demand"],
                "selection_ondelete": {"On Demand": "clear"},
            }
        )
        self.assertEqual(baseline, {"values": ["To Stock", "On Demand"], "ondelete": {"On Demand": "clear"}})

    async def test_non_selection_and_unstored_fields_are_skipped(self):
        # A non-Selection has no choice set; an unstored field has no column, so no rows.
        self.assertIsNone(_selection_baseline({"type": "Char", "store": True, "choices": None}))
        self.assertIsNone(
            _selection_baseline({"type": "Selection", "store": False, "choices": ["A", "B"]})
        )

    async def test_malformed_or_absent_baseline_reads_as_none(self):
        # A DB that predates the column, and a row somebody corrupted, must both read as
        # "no baseline" rather than raising mid-upgrade.
        self.assertIsNone(_read_baseline(None))
        self.assertIsNone(_read_baseline(""))
        self.assertIsNone(_read_baseline("not json"))
        self.assertIsNone(_read_baseline("[1, 2, 3]"))
        self.assertEqual(
            _read_baseline('{"values": ["A"], "ondelete": {"A": "clear"}}'),
            {"values": ["A"], "ondelete": {"A": "clear"}},
        )


class TestReconcileOrphans(TestCase):
    """The two policies, against a real table."""

    async def _scratch_table(self):
        env = env_ctx.get()
        await env.conn.execute(
            'CREATE TEMP TABLE sel_recon_probe (id serial PRIMARY KEY, state varchar(30))'
        )
        return env.conn

    async def test_clear_policy_nulls_the_rows(self):
        conn = await self._scratch_table()
        await conn.execute(
            "INSERT INTO sel_recon_probe (state) VALUES ('Retired'), ('Retired'), ('Kept')"
        )
        await _reconcile_orphans(
            conn, "sel_recon_probe", "state", {"Retired"}, {"Retired": "clear"}, False, None
        )
        rows = await conn.fetch("SELECT state FROM sel_recon_probe ORDER BY id")
        self.assertEqual([r["state"] for r in rows], [None, None, "Kept"])

    async def test_replacement_policy_moves_the_rows(self):
        conn = await self._scratch_table()
        await conn.execute("INSERT INTO sel_recon_probe (state) VALUES ('Manufacture'), ('Pull')")
        await _reconcile_orphans(
            conn, "sel_recon_probe", "state", {"Manufacture"}, {"Manufacture": "Pull"}, True, None
        )
        rows = await conn.fetch("SELECT state FROM sel_recon_probe ORDER BY id")
        self.assertEqual([r["state"] for r in rows], ["Pull", "Pull"])

    async def test_required_field_without_a_policy_is_left_alone(self):
        # Blanking a required field swaps one validation failure for another, and inventing a
        # replacement would be a guess about business meaning. Reported, not guessed at.
        conn = await self._scratch_table()
        await conn.execute("INSERT INTO sel_recon_probe (state) VALUES ('Orphan')")
        await _reconcile_orphans(conn, "sel_recon_probe", "state", {"Orphan"}, {}, True, None)
        rows = await conn.fetch("SELECT state FROM sel_recon_probe")
        self.assertEqual([r["state"] for r in rows], ["Orphan"])

    async def test_required_field_dropping_an_unused_choice_says_nothing(self):
        # The baseline diff says a choice was OFFERED, not that anyone chose it. Warning that
        # rows "will fail validation" when none hold the value is an alarm about nothing.
        conn = await self._scratch_table()
        await conn.execute("INSERT INTO sel_recon_probe (state) VALUES ('Kept')")
        with _dump_warnings() as warnings:
            await _reconcile_orphans(conn, "sel_recon_probe", "state", {"Orphan"}, {}, True, None)
        self.assertEqual(warnings, [])

    async def test_required_field_with_stranded_rows_reports_how_many(self):
        conn = await self._scratch_table()
        await conn.execute("INSERT INTO sel_recon_probe (state) VALUES ('Orphan'), ('Orphan')")
        with _dump_warnings() as warnings:
            await _reconcile_orphans(conn, "sel_recon_probe", "state", {"Orphan"}, {}, True, None)
        self.assertEqual(len(warnings), 1)
        self.assertIn("2 row(s)", warnings[0])

    async def test_optional_field_without_a_policy_defaults_to_clear(self):
        conn = await self._scratch_table()
        await conn.execute("INSERT INTO sel_recon_probe (state) VALUES ('Orphan')")
        await _reconcile_orphans(conn, "sel_recon_probe", "state", {"Orphan"}, {}, False, None)
        rows = await conn.fetch("SELECT state FROM sel_recon_probe")
        self.assertEqual([r["state"] for r in rows], [None])


class TestCompanyScopedReconcile(TestCase):
    """A `company_scoped` Selection is a JSONB object keyed by company, not a plain column.

    This is the shape that broke a real upgrade: the sweep read the column expecting text and
    got a dict back, and the plain-column UPDATE would have compared jsonb against text. Each
    company answered the setting separately, so only the companies that chose the retired value
    may move — the rest keep theirs.
    """

    async def _scratch_table(self):
        env = env_ctx.get()
        await env.conn.execute(
            "CREATE TEMP TABLE sel_scoped_probe (id serial PRIMARY KEY, mode jsonb DEFAULT '{}'::jsonb)"
        )
        return env.conn

    async def test_distinct_values_reads_through_the_json_object(self):
        conn = await self._scratch_table()
        await conn.execute(
            """INSERT INTO sel_scoped_probe (mode) VALUES
               ('{"1": "Test", "2": "Retired"}'::jsonb), ('{}'::jsonb), ('{"3": "Test"}'::jsonb)"""
        )
        rows = await conn.fetch(_distinct_values_sql("sel_scoped_probe", "mode", True))
        # Text, not dicts — reading these as a plain column is what raised "unhashable type".
        self.assertEqual(sorted(r["value"] for r in rows), ["Retired", "Test"])

    async def test_clear_drops_only_the_choosing_company_key(self):
        conn = await self._scratch_table()
        await conn.execute(
            """INSERT INTO sel_scoped_probe (mode) VALUES
               ('{"1": "Retired", "2": "Kept"}'::jsonb),
               ('{"1": "Kept"}'::jsonb),
               ('{"1": "Retired"}'::jsonb)"""
        )
        await _reconcile_orphans(
            conn, "sel_scoped_probe", "mode", {"Retired"}, {"Retired": "clear"}, False, None, True
        )
        rows = await conn.fetch("SELECT mode FROM sel_scoped_probe ORDER BY id")
        modes = [json.loads(r["mode"]) if isinstance(r["mode"], str) else r["mode"] for r in rows]
        # Company 2's answer survives; company 1's is removed rather than stored as null, because
        # an absent key is what "not configured" means to the settings layer.
        self.assertEqual(modes[0], {"2": "Kept"})
        self.assertEqual(modes[1], {"1": "Kept"}, "a row holding no retired value must not be rewritten")
        self.assertEqual(modes[2], {})

    async def test_replacement_moves_only_the_matching_keys(self):
        conn = await self._scratch_table()
        await conn.execute(
            """INSERT INTO sel_scoped_probe (mode) VALUES
               ('{"1": "Manufacture", "2": "Push"}'::jsonb), ('{"1": "Push"}'::jsonb)"""
        )
        await _reconcile_orphans(
            conn, "sel_scoped_probe", "mode", {"Manufacture"}, {"Manufacture": "Pull"}, True, None, True
        )
        rows = await conn.fetch("SELECT mode FROM sel_scoped_probe ORDER BY id")
        modes = [json.loads(r["mode"]) if isinstance(r["mode"], str) else r["mode"] for r in rows]
        self.assertEqual(modes[0], {"1": "Pull", "2": "Push"})
        self.assertEqual(modes[1], {"1": "Push"})

    async def test_a_row_with_no_stored_answer_is_untouched(self):
        # The empty object is the column's own default — every unconfigured record carries it,
        # and reconciliation must never turn "nobody chose" into a write.
        conn = await self._scratch_table()
        await conn.execute("INSERT INTO sel_scoped_probe (mode) VALUES ('{}'::jsonb)")
        await _reconcile_orphans(
            conn, "sel_scoped_probe", "mode", {"Retired"}, {"Retired": "clear"}, False, None, True
        )
        row = await conn.fetchval("SELECT mode FROM sel_scoped_probe")
        self.assertEqual(json.loads(row) if isinstance(row, str) else row, {})


class TestRegistryDumpReconciles(TestCase):
    """End-to-end through the real registry dump, on a real model."""

    async def _a_reconcilable_selection(self):
        """Find a stored, optional Selection on a real, populated table.

        Chosen from the live registry rather than hardcoded so the test doesn't rot when the
        model it happened to name changes shape.
        """
        env = env_ctx.get()
        Field = env("Field")
        registry_by_id = {m.id: m for m in await env("ModelRegistry").filter().all()}
        # Deliberately NOT fetch_related("model"): hydrating the relation replaces the raw FK
        # in the record's stored data, and the dump keys its lookup on that id. Resolving the
        # ModelRegistry separately keeps the records in the state the dump expects to find.
        candidates = await Field.filter(type="Selection", store=True, required=False).all()
        # Sorted so the chosen field is the same on every run — an arbitrary pick made this
        # test land on a different model each time, which is not a property worth having.
        for field_row in sorted(candidates, key=lambda f: (f.model_id or 0, f.name)):
            model_reg = registry_by_id.get(field_row.model_id)
            if not model_reg or not model_reg.table_name or model_reg.is_transient:
                continue
            # Never the registry's own tables. Narrowing `Field.type` while the dump is busy
            # writing `type='Selection'` rows into that very table is circular, and says
            # nothing about the behaviour under test.
            if model_reg.table_name in ("field", "modelregistry"):
                continue
            info = env.model_registry.get(model_reg.model, {}).get("fields", {}).get(field_row.name)
            if not info or len(info.get("choices") or []) < 2:
                continue
            try:
                populated = await env.conn.fetchval(
                    f'SELECT count(*) FROM "{model_reg.table_name}"'
                )
            except Exception:
                continue
            if populated:
                return field_row, model_reg, info
        self.skipTest("no populated optional Selection column available in this database")

    async def _assert_moved_off(self, table, column, row_id, victim, offered, why=""):
        """The row must no longer hold the retired value, and must hold something the field
        still offers.

        Asserted this way rather than as "the column is NULL" because clearing is only ONE
        of the two outcomes: a choice whose contributing module recorded a removal policy is
        MOVED to the replacement that policy names. Which of the two applies depends on the
        field this fixture happens to land on — `ActivityType.action_type` carries
        `{"Meeting": "None"}`, so its rows move to the "None" CHOICE (a string that reads
        like a null and is not one), while a policy-less choice is cleared. Both satisfy the
        thing that actually matters: no row is left unwritable.
        """
        env = env_ctx.get()
        landed = await env.conn.fetchval(
            f'SELECT "{column}" FROM "{table}" WHERE id = $1', row_id
        )
        self.assertNotEqual(
            landed,
            victim,
            why or (
                f"{table}.{column} still holds {victim!r}, which the field no longer offers — "
                "the row is unwritable and nothing reconciled it"
            ),
        )
        if landed is not None:
            self.assertIn(
                landed,
                [c for c in offered if c != victim],
                f"{table}.{column} was moved to {landed!r}, which the field does not offer either",
            )

    async def test_shrink_between_dumps_is_reconciled(self):
        """The real sequence: the set is baselined, then a later composition offers less.

        Driven by mutating the composed registry rather than hand-writing the baseline, so
        the assertion covers the actual wiring — dump stamps, dump diffs, dump reconciles.
        """
        env = env_ctx.get()
        field_row, model_reg, info = await self._a_reconcilable_selection()
        table, column = model_reg.table_name, field_row.name
        original = list(info["choices"])
        victim = original[-1]

        # Baseline the set as it stands, then put a row on the choice about to disappear.
        await dump_model_registry(env)
        target_id = await env.conn.fetchval(f'SELECT id FROM "{table}" ORDER BY id LIMIT 1')
        await env.conn.execute(
            f'UPDATE "{table}" SET "{column}" = $1 WHERE id = $2', victim, target_id
        )

        # The registry is process-global, so the narrowing must be undone whatever happens.
        info["choices"] = [c for c in original if c != victim]
        try:
            await dump_model_registry(env)
        finally:
            info["choices"] = original

        await self._assert_moved_off(table, column, target_id, victim, original)

    async def test_database_with_no_baseline_is_swept_from_the_data(self):
        """The historical case: a database upgraded from before the baseline column existed.

        There is nothing to diff against, so the data itself is asked. Without this, drift
        that predates the column would be stamped as though it had always been correct —
        which is exactly the state the stranded sale line was in.
        """
        env = env_ctx.get()
        field_row, model_reg, info = await self._a_reconcilable_selection()
        table, column = model_reg.table_name, field_row.name

        original = list(info["choices"])
        victim = original[-1]
        target_id = await env.conn.fetchval(f'SELECT id FROM "{table}" ORDER BY id LIMIT 1')
        await env.conn.execute(
            f'UPDATE "{table}" SET "{column}" = $1 WHERE id = $2', victim, target_id
        )
        # Strip the baseline the way an old database would have it: absent. Raw SQL, then drop
        # the ORM caches — the dump reads these rows back through the ORM and would otherwise
        # be served the pre-update instance.
        await env.conn.execute("UPDATE field SET choices = NULL WHERE id = $1", field_row.id)
        invalidate_all_caches(env.db_name)

        # The registry is process-global, so the narrowing must be undone whatever happens.
        info["choices"] = [c for c in original if c != victim]
        try:
            await dump_model_registry(env)
        finally:
            info["choices"] = original

        await self._assert_moved_off(
            table, column, target_id, victim, original,
            "pre-baseline drift must be swept from the data, not baselined as correct",
        )


class TestLedgerDispositionIsAPolicy(TestCase):
    """A recorded `rename_selection`/`clear_selection` answers "what happens to these rows".

    Ledger replay runs AFTER the registry dump, so the dump used to see the old value still
    in the rows, find no field-declared policy, and warn about a required field the very next
    step was about to carry — NotificationPreference.preference ("App" -> "In App", core
    entry 44) printed exactly that on every upgrade that crossed it.
    """

    async def test_ledger_entries_are_read_as_policies(self):
        policies = await _ledger_selection_policies(env_ctx.get())
        self.assertEqual(
            policies.get(("NotificationPreference", "preference"), {}).get("App"), "In App"
        )

    async def test_renamed_choice_is_carried_without_a_warning(self):
        env = env_ctx.get()
        conn = env.conn
        await conn.execute(
            "CREATE TEMP TABLE sel_ledger_probe (id serial PRIMARY KEY, preference varchar(20))"
        )
        await conn.execute("INSERT INTO sel_ledger_probe (preference) VALUES ('App'), ('Email')")
        policies = (await _ledger_selection_policies(env)).get(
            ("NotificationPreference", "preference"), {}
        )
        with _dump_warnings() as warnings:
            await _reconcile_orphans(
                conn, "sel_ledger_probe", "preference", {"App"}, policies, True, None
            )
        self.assertEqual(warnings, [])
        rows = await conn.fetch("SELECT preference FROM sel_ledger_probe ORDER BY id")
        self.assertEqual([r["preference"] for r in rows], ["In App", "Email"])
