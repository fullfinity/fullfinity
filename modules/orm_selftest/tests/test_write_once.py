# SPDX-License-Identifier: Apache-2.0
"""A save writes each changed row once per table, and writes the values it was given.

Two shortcuts in the write path, each pinned here against the raw row:

* A flush that changes several rows of one table sends ONE statement carrying per-row values
  (`UPDATE ... FROM unnest(...)`), not one statement per row. A column whose type has no
  safe array cast (JSON, a file, a per-company map) keeps the per-row form.
* A stored computed value that already equals what the database holds is not written again.
  The cascade re-reads the rows it recomputes, and used to re-write every one of them even
  when the flush had just written the same value.

The second is only safe if "what the database holds" stays true after every write — a value
written, then recomputed back to where it started, must be written back. That trap is a test
of its own.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k write_once
"""

import datetime
from contextlib import contextmanager
from unittest import mock

from fullfinity.engine.base import get_model
from fullfinity.engine.live_views import LiveConnection
from fullfinity.engine.testing import TestCase


@contextmanager
def _updates_to(table):
    """Collect every UPDATE statement sent to `table` while the block runs — a batch sent
    with executemany counted once per row, because that is how Postgres runs it."""
    seen = []
    originals = {name: getattr(LiveConnection, name) for name in ("execute", "executemany")}

    def wrap(name):
        async def call(self, query, *args, **kwargs):
            text = " ".join(str(query).split())
            if text.upper().startswith("UPDATE") and f'"{table}"' in text:
                # executemany runs the statement once per row server-side: count each.
                rows = len(args[0]) if name == "executemany" and args else 1
                seen.extend([text] * rows)
            return await originals[name](self, query, *args, **kwargs)

        return call

    with mock.patch.object(LiveConnection, "execute", wrap("execute")), mock.patch.object(
        LiveConnection, "executemany", wrap("executemany")
    ):
        yield seen


class _Base(TestCase):
    async def _raw(self, model_name, record_id, column):
        """What Postgres holds, with the ORM out of the way."""
        await get_model(model_name).flush()
        table = get_model(model_name)._table_name
        row = await self.env.conn.fetchrow(
            f'SELECT "{column}" FROM "{table}" WHERE id = $1', record_id
        )
        return row[column] if row else None


class OrmBatchedFlushTest(_Base):
    """Several changed rows of one table: one statement, every value where it belongs."""

    async def _scalars(self, n):
        Scalar = get_model("OrmScalar")
        return list(await Scalar.create([{"name": f"S{i}"} for i in range(n)]))

    async def test_rows_changed_together_are_written_in_one_statement(self):
        rows = await self._scalars(3)
        await get_model("OrmScalar").flush()
        with _updates_to("ormscalar") as seen:
            for i, row in enumerate(rows):
                await row.update(count=10 + i, ratio=1.5 * i, enabled=bool(i % 2))
            await get_model("OrmScalar").flush()
        self.assertEqual(
            len(seen), 1,
            f"three rows changed in one flush were written by {len(seen)} statements",
        )
        for i, row in enumerate(rows):
            self.assertEqual(await self._raw("OrmScalar", row.id, "count"), 10 + i)
            self.assertEqual(await self._raw("OrmScalar", row.id, "ratio"), 1.5 * i)
            self.assertEqual(await self._raw("OrmScalar", row.id, "enabled"), bool(i % 2))

    async def test_every_castable_type_lands_on_its_own_row(self):
        rows = await self._scalars(3)
        await get_model("OrmScalar").flush()
        values = [
            {
                "name": f"Renamed {i}",
                "note": f"note {i}",
                "count": i,
                "big_count": 10_000_000_000 + i,
                "ratio": i / 4,
                "reading": None if i == 1 else float(i),
                "cap": None if i == 2 else i,
                "enabled": i == 1,
                "start_date": datetime.date(2026, 1, 1 + i),
                "start_time": datetime.datetime(2026, 1, 1, 8 + i, 30),
                "state": ["Draft", "Done", "Draft"][i],
            }
            for i in range(3)
        ]
        with _updates_to("ormscalar") as seen:
            for row, vals in zip(rows, values):
                await row.update(**vals)
            await get_model("OrmScalar").flush()
        self.assertEqual(len(seen), 1, "every column here has a safe cast")
        for row, vals in zip(rows, values):
            for column, expected in vals.items():
                self.assertEqual(
                    await self._raw("OrmScalar", row.id, column), expected,
                    f"{column} on row {row.name!r}",
                )

    async def test_a_json_column_keeps_the_per_row_write_and_its_values(self):
        rows = await self._scalars(3)
        await get_model("OrmScalar").flush()
        for i, row in enumerate(rows):
            await row.update(payload={"row": i, "items": list(range(i))})
        await get_model("OrmScalar").flush()
        Scalar = get_model("OrmScalar")
        for i, row in enumerate(rows):
            fresh = await Scalar.filter(id=row.id).first()
            self.assertEqual(fresh.payload, {"row": i, "items": list(range(i))})

    async def test_an_encrypted_column_round_trips_through_the_batch(self):
        rows = await self._scalars(2)
        await get_model("OrmScalar").flush()
        for i, row in enumerate(rows):
            await row.update(secret=f"secret-{i}")
        await get_model("OrmScalar").flush()
        Scalar = get_model("OrmScalar")
        for i, row in enumerate(rows):
            fresh = await Scalar.filter(id=row.id).first()
            self.assertEqual(fresh.secret, f"secret-{i}")


class OrmComputedWrittenOnceTest(_Base):
    """A recomputed value is written when it differs from the row, and only then."""

    async def _rollup_with_lines(self, amounts):
        Hub = get_model("OrmHub")
        Rollup = get_model("OrmRollup")
        Line = get_model("OrmRollupLine")
        hub = (await Hub.create(name="Hub"))[0]
        rollup = (await Rollup.create(name="Rollup", hub=hub.id))[0]
        lines = list(await Line.create(
            [{"rollup": rollup.id, "name": f"L{i}", "amount": a} for i, a in enumerate(amounts)]
        ))
        await Line.flush()
        return rollup, lines

    async def test_editing_several_lines_writes_the_parent_once_per_dependency_level(self):
        """Three lines edited in one save: their parent is written once per LEVEL of its
        dependencies, not once per line. Two levels here — the totals over the lines, then
        `doubled_total`, which is computed from the parent's own total and so settles a pass
        later."""
        rollup, lines = await self._rollup_with_lines([1.0, 2.0, 3.0])
        Line = get_model("OrmRollupLine")
        with _updates_to("ormrollup") as seen:
            for line in lines:
                await line.update(amount=line.amount + 10)
            await Line.flush()
        self.assertEqual(await self._raw("OrmRollup", rollup.id, "line_total"), 36.0)
        self.assertEqual(await self._raw("OrmRollup", rollup.id, "doubled_total"), 72.0)
        self.assertLessEqual(
            len(seen), 2,
            f"the parent was written {len(seen)} times for one save of three lines",
        )

    async def test_a_value_recomputed_back_to_where_it_started_is_written_back(self):
        """10 -> 20 (written) -> 10. Comparing against the value LOADED, the last step looks
        like "no change" and the row keeps 20. The comparison must be against what the
        database holds now."""
        rollup, lines = await self._rollup_with_lines([10.0])
        Line = get_model("OrmRollupLine")
        line = lines[0]
        self.assertEqual(await self._raw("OrmRollup", rollup.id, "line_total"), 10.0)

        await line.update(amount=20.0)
        await Line.flush()
        self.assertEqual(await self._raw("OrmRollup", rollup.id, "line_total"), 20.0)

        await line.update(amount=10.0)
        await Line.flush()
        self.assertEqual(
            await self._raw("OrmRollup", rollup.id, "line_total"), 10.0,
            "the total went back to its starting value in memory but the row kept 20",
        )

    async def test_an_unchanged_recompute_writes_nothing(self):
        rollup, lines = await self._rollup_with_lines([4.0, 5.0])
        Line = get_model("OrmRollupLine")
        with _updates_to("ormrollup") as seen:
            # A change the totals do not depend on.
            await lines[0].update(name="Renamed")
            await Line.flush()
        self.assertEqual(await self._raw("OrmRollup", rollup.id, "line_total"), 9.0)
        self.assertEqual(seen, [], "renaming a line rewrote its parent's unchanged totals")


class OrmIdentifierTest(_Base):
    """A new record's identifier is `<Model>_<uuid>` with a TIME-ORDERED uuid.

    Every table carries a unique index on `identifier`; a random uuid lands on a random page
    of it, which turns into a disk read per create once the table outgrows memory. Nothing
    raises if it goes back to random — saving just gets slower as data grows — so it is
    pinned here.
    """

    def _assert_time_ordered(self, identifier, model_name):
        import uuid

        prefix, _, value = identifier.partition("_")
        self.assertEqual(prefix, model_name)
        self.assertEqual(uuid.UUID(value).version, 7, f"{identifier} is not a time-ordered uuid")

    async def test_created_records_get_time_ordered_identifiers_in_creation_order(self):
        rows = list(await get_model("OrmScalar").create([{"name": f"I{i}"} for i in range(3)]))
        idents = [await self._raw("OrmScalar", row.id, "identifier") for row in rows]
        for ident in idents:
            self._assert_time_ordered(ident, "OrmScalar")
        self.assertEqual(len(set(idents)), 3)


class OrmTableFillTest(_Base):
    """Every model table leaves room on its pages for a row's next version.

    Without it an update that touches no indexed column still writes a new entry into every
    index of the table — and every table carries several. Nothing raises when the setting is
    lost; updates just get slower, so it is pinned.
    """

    async def test_model_tables_leave_room_on_each_page(self):
        from fullfinity.engine.db import TABLE_FILLFACTOR

        options = await self.env.conn.fetchval(
            "SELECT reloptions FROM pg_class WHERE relname = $1", get_model("OrmScalar")._table_name
        )
        self.assertIn(f"fillfactor={TABLE_FILLFACTOR}", options or [])
        packed = await self.env.conn.fetch(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relkind = 'r' AND c.relname = ANY($1::text[]) "
            "AND NOT (coalesce(c.reloptions, '{}') @> ARRAY[$2::text])",
            [get_model(name)._table_name for name in ("OrmScalar", "OrmRollup", "OrmRollupLine", "User", "Contact")],
            f"fillfactor={TABLE_FILLFACTOR}",
        )
        self.assertEqual([r["relname"] for r in packed], [])


class OrmOwnComputeFoldTest(_Base):
    """An edit and the stored values it recomputes on the same row go out together — but
    only when the compute read nothing from the database."""

    async def test_an_edit_and_its_own_recomputed_value_are_one_write(self):
        Calc = get_model("OrmSameRowCalc")
        rows = list(await Calc.create([{"name": f"R{i}", "value": i} for i in range(3)]))
        await Calc.flush()
        with _updates_to(Calc._table_name) as seen:
            for row in rows:
                await row.update(value=row.value + 10)
            await Calc.flush()
        self.assertEqual(len(seen), 1, f"three edited rows were written by {len(seen)} statements")
        for i, row in enumerate(rows):
            self.assertEqual(await self._raw("OrmSameRowCalc", row.id, "value"), i + 10)
            self.assertEqual(await self._raw("OrmSameRowCalc", row.id, "doubled"), (i + 10) * 2)

    async def test_a_compute_that_queries_sees_the_edit(self):
        """value 1 + 3 = 4; edit the first to 5: shares become 5/8 and 3/8. Computed before
        the write, the query would see a total of 4 and store 5/4."""
        Calc = get_model("OrmQueriedCalc")
        first, second = list(await Calc.create([{"name": "A", "value": 1.0}, {"name": "B", "value": 3.0}]))
        await Calc.flush()
        sent = []
        original = LiveConnection.execute

        async def spy(conn, query, *args, **kwargs):
            if " ".join(str(query).split()).upper().startswith(f'UPDATE "{Calc._table_name.upper()}"'):
                for arg in args:
                    sent.extend(arg if isinstance(arg, list) else [arg])
            return await original(conn, query, *args, **kwargs)

        with mock.patch.object(LiveConnection, "execute", spy):
            await first.update(value=5.0)
            await Calc.flush()
        self.assertEqual(await self._raw("OrmQueriedCalc", first.id, "value"), 5.0)
        self.assertAlmostEqual(await self._raw("OrmQueriedCalc", first.id, "share"), 5.0 / 8.0)
        # Not even briefly: a share computed from the pre-edit total must never be written.
        self.assertNotIn(5.0 / 4.0, sent, "a share computed before the edit reached the database was written")
