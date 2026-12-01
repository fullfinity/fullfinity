# SPDX-License-Identifier: Apache-2.0
"""Volume, and values at the edge of what a field accepts.

Every other test in the zoo uses one to three records and comfortable values. Two whole
classes of defect are invisible at that size:

  * anything that only appears past a BOUNDARY — the bind-parameter ceiling that splits one
    INSERT into several, a deferred write that has to land before the next read, an
    aggregate recomputed per chunk rather than per parent;
  * anything about a value that is *almost* nothing — `""` against `None`, `0` against
    unset, `False` against absent. Those pairs are distinct facts the whole tree depends on
    telling apart, and a converter that conflates them fails in the direction of silence.

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k scale_and_edges
"""

from datetime import date, datetime

from fullfinity.engine.base import get_model, FullfinityError
from fullfinity.engine.testing import TestCase


class _Base(TestCase):
    async def _hub(self, **vals):
        vals.setdefault("name", "Hub")
        return (await get_model("OrmHub").create(**vals))[0]


class BulkWriteTest(_Base):
    """Volume, and the chunk boundary a bulk INSERT is split on."""

    async def test_a_bulk_create_returns_every_record_in_caller_order(self):
        Ordered = get_model("OrmOrdered")
        rows = await Ordered.create(
            [{"name": f"bulk-{i:04d}", "sequence": i} for i in range(500)]
        )
        self.assertEqual(len(rows), 500)
        self.assertEqual(
            [r.name for r in rows][:3], ["bulk-0000", "bulk-0001", "bulk-0002"],
            "RETURNING rows must line up with the caller's order — index i is record i",
        )
        self.assertEqual(len({r.id for r in rows}), 500, "ids must be distinct")

    async def test_a_bulk_create_survives_the_bind_parameter_ceiling(self):
        """Past the ceiling one INSERT becomes several. The split is invisible to the
        caller only if every chunk lands and the order holds across them."""
        Flags = get_model("OrmFlags")
        rows = await Flags.create([
            {"name": f"wide-{i:04d}", "optional_code": f"c{i}", "number_default": i}
            for i in range(1200)
        ])
        self.assertEqual(len(rows), 1200)
        await Flags.flush()
        stored = await self.env.conn.fetchval(
            f'SELECT COUNT(*) FROM "{Flags._table_name}" WHERE name LIKE $1', "wide-%"
        )
        self.assertEqual(stored, 1200, "a chunk went missing between the split INSERTs")

    async def test_a_bulk_update_reaches_every_row(self):
        Ordered = get_model("OrmOrdered")
        await Ordered.create([{"name": f"upd-{i}", "sequence": 1} for i in range(200)])
        rows = await Ordered.filter(name__startswith="upd-").all()
        await Ordered.update(rows, sequence=99)
        await Ordered.flush()

        stragglers = await self.env.conn.fetchval(
            f'SELECT COUNT(*) FROM "{Ordered._table_name}" '
            f'WHERE name LIKE $1 AND sequence <> 99', "upd-%"
        )
        self.assertEqual(stragglers, 0)

    async def test_an_aggregate_is_correct_after_a_bulk_child_insert(self):
        rollup = (await get_model("OrmRollup").create(name="R", hub=(await self._hub()).id))[0]
        await get_model("OrmRollupLine").create(
            [{"rollup": rollup.id, "amount": 1.0} for _ in range(150)]
        )
        await get_model("OrmRollup").flush()
        row = await self.env.conn.fetchrow(
            f'SELECT line_count, line_total FROM "{get_model("OrmRollup")._table_name}" '
            f'WHERE id = $1', rollup.id
        )
        self.assertEqual(row["line_count"], 150)
        self.assertEqual(row["line_total"], 150.0)

    async def test_a_deferred_write_lands_before_the_next_read_of_that_model(self):
        """`update()` may buffer the SQL. The buffer is only safe if a read of the same
        model materialises it first — otherwise a query answers from a row the caller has
        already changed."""
        Ordered = get_model("OrmOrdered")
        record = (await Ordered.create(name="deferred", sequence=1))[0]
        await record.update(sequence=42)

        found = await Ordered.filter(sequence=42, name="deferred").first()
        self.assertIsNotNone(
            found, "a buffered write was not materialised before a query that depends on it"
        )

    async def test_a_bulk_delete_removes_every_row(self):
        Ordered = get_model("OrmOrdered")
        await Ordered.create([{"name": f"del-{i}"} for i in range(120)])
        await Ordered.filter(name__startswith="del-").delete()
        self.assertEqual(await Ordered.filter(name__startswith="del-").count(), 0)


class EmptyValueTest(_Base):
    """`""` against `None`, `0` against unset, `False` against absent.

    Distinct facts that a careless converter collapses into one, always in the direction of
    silence: the value reads as absent and the code that checks for it takes the wrong
    branch without raising.
    """

    async def _scalar(self, **vals):
        vals.setdefault("name", "Edge")
        return (await get_model("OrmScalar").create(**vals))[0]

    async def _reload(self, record):
        Scalar = get_model("OrmScalar")
        await Scalar.flush()
        return await Scalar.filter(id=record.id).first()

    async def test_zero_survives_and_is_not_read_as_unset(self):
        record = await self._scalar(count=0, ratio=0.0)
        fresh = await self._reload(record)
        self.assertEqual(fresh.count, 0)
        self.assertEqual(fresh.ratio, 0.0)
        raw = await self.env.conn.fetchrow(
            f'SELECT count, ratio FROM "{get_model("OrmScalar")._table_name}" WHERE id = $1',
            record.id,
        )
        self.assertEqual(raw["count"], 0, "0 was stored as NULL — a value became an absence")

    async def test_false_survives_and_is_not_read_as_unset(self):
        record = await self._scalar(enabled=False)
        fresh = await self._reload(record)
        self.assertEqual(fresh.enabled, False, "False was stored as NULL — off became absent")

    async def test_an_empty_json_object_is_not_null(self):
        record = await self._scalar(payload={})
        fresh = await self._reload(record)
        self.assertEqual(fresh.payload, {}, "an empty JSON object collapsed to NULL")

    async def test_a_json_null_inside_a_payload_survives(self):
        record = await self._scalar(payload={"key": None})
        fresh = await self._reload(record)
        self.assertEqual(fresh.payload, {"key": None})

    async def test_a_negative_number_survives(self):
        record = await self._scalar(count=-7, ratio=-1.5)
        fresh = await self._reload(record)
        self.assertEqual(fresh.count, -7)
        self.assertEqual(fresh.ratio, -1.5)


class BoundaryValueTest(_Base):
    """The largest, smallest and strangest values each type claims to hold."""

    async def _scalar(self, **vals):
        vals.setdefault("name", "Bound")
        return (await get_model("OrmScalar").create(**vals))[0]

    async def test_a_char_at_exactly_max_length_is_accepted(self):
        exact = "x" * 255
        record = await self._scalar(name=exact)
        await get_model("OrmScalar").flush()
        fresh = await get_model("OrmScalar").filter(id=record.id).first()
        self.assertEqual(len(fresh.name), 255)

    async def test_a_char_over_max_length_is_refused(self):
        """Enforced by the ORM now, not left to the column."""
        with self.assertRaises(FullfinityError):
            await self._scalar(name="x" * 256)

    async def test_unicode_and_emoji_round_trip_intact(self):
        text = "café — 日本語 — 🧪 — ß"
        record = await self._scalar(note=text)
        await get_model("OrmScalar").flush()
        fresh = await get_model("OrmScalar").filter(id=record.id).first()
        self.assertEqual(fresh.note, text)

    async def test_a_quote_and_a_backslash_survive(self):
        """Not an injection test — a reminder that values are parameters, never text."""
        text = "O'Brien \\ \"quoted\" -- ; DROP"
        record = await self._scalar(note=text)
        await get_model("OrmScalar").flush()
        fresh = await get_model("OrmScalar").filter(id=record.id).first()
        self.assertEqual(fresh.note, text)

    async def test_a_bigint_holds_a_value_past_the_32_bit_ceiling(self):
        record = await self._scalar(big_count=2**40)
        await get_model("OrmScalar").flush()
        fresh = await get_model("OrmScalar").filter(id=record.id).first()
        self.assertEqual(fresh.big_count, 2**40)

    async def test_date_boundaries_round_trip(self):
        record = await self._scalar(
            start_date=date(1900, 1, 1), start_time=datetime(2099, 12, 31, 23, 59, 59)
        )
        await get_model("OrmScalar").flush()
        fresh = await get_model("OrmScalar").filter(id=record.id).first()
        self.assertEqual(fresh.start_date, date(1900, 1, 1))
        self.assertEqual(fresh.start_time.year, 2099)

    async def test_an_integer_given_as_a_numeric_string_is_coerced(self):
        """What a form payload actually sends."""
        record = await self._scalar(count="42")
        await get_model("OrmScalar").flush()
        fresh = await get_model("OrmScalar").filter(id=record.id).first()
        self.assertEqual(fresh.count, 42)


class PartitionedGroupCountTest(_Base):
    """A grouped page loads a few rows per group and reports how many there ARE.

    `with_partition_limit` exists so a board can show twenty cards per column without
    fetching thousands, and the window column `_partition_total` it adds is the only thing
    that says more rows exist behind that limit. Lose it and nothing breaks loudly: the
    column shows its twenty cards, labels itself "(20)", and offers no way to reach the
    rest — a full pipeline reads as an empty one.

    It is invisible below the boundary. Every group here holds MORE rows than the limit
    asks for, because a group of three under a limit of twenty cannot tell a carried count
    from a dropped one.
    """

    LIMIT = 2
    PER_GROUP = 5
    GROUPS = ("alpha", "beta", "gamma")

    async def _populate(self):
        await get_model("OrmHub").create(
            [
                {"name": f"{reference}-{index}", "reference": reference}
                for reference in self.GROUPS
                for index in range(self.PER_GROUP)
            ]
        )

    def _partitioned(self):
        return get_model("OrmHub").filter(reference__in=list(self.GROUPS)).with_partition_limit(
            ["reference"], self.LIMIT
        )

    async def test_a_partition_limited_page_carries_each_groups_full_count(self):
        """The columnar page path — what a serialized list actually goes through."""
        from fullfinity.engine.utils import serialize

        await self._populate()
        rows = await serialize(await self._partitioned().all(), ["id", "name", "reference"])

        self.assertEqual(len(rows), self.LIMIT * len(self.GROUPS), "the row limit did not apply")
        self.assertEqual(
            {row["reference"]: row.get("_partition_total") for row in rows},
            {reference: self.PER_GROUP for reference in self.GROUPS},
            "a limited group must still report how many rows it has",
        )

    async def test_the_flat_read_path_carries_the_same_count(self):
        """`serialize_flat_rows` answers the same question through a projection, and a
        projection lists the FIELDS it wants — which is how it dropped a column that is not
        one. The two paths are chosen by the shape of the request, so a caller cannot know
        which one answered it; they have to agree."""
        from fullfinity.engine.utils import serialize, serialize_flat_rows

        await self._populate()
        fields = ["id", "name", "reference"]
        flat = await serialize_flat_rows(self._partitioned(), get_model("OrmHub"), fields)
        self.assertIsNotNone(flat, "the flat path declined — this test would prove nothing")

        self.assertEqual(
            {row["reference"]: row.get("_partition_total") for row in flat},
            {reference: self.PER_GROUP for reference in self.GROUPS},
            "the projection dropped the count",
        )

        # Agreement on its own would be satisfied by both paths dropping it, which is
        # exactly the state this test exists to catch — so the count is asserted above
        # first, and the two are compared second.
        page = await serialize(await self._partitioned().all(), fields)
        self.assertEqual(
            [row.get("_partition_total") for row in flat],
            [row.get("_partition_total") for row in page],
            "the two read paths disagree about a group's size",
        )

    async def test_a_plain_page_read_carries_no_partition_key(self):
        """The other half: a read that asked for no grouping must not be handed the key.

        The client keeps the payload AS the record and offers it back on save, where a key
        the model does not declare is refused — so volunteering `_partition_total: null` on
        an ordinary list turns into a save the server itself blocks.
        """
        from fullfinity.engine.utils import serialize

        await self._populate()
        rows = await serialize(
            await get_model("OrmHub").filter(reference__in=list(self.GROUPS)).all(),
            ["id", "name", "reference"],
        )
        leaked = [key for row in rows for key in row if key.startswith("_partition")]
        self.assertEqual(leaked, [], f"a plain read volunteered internal keys: {set(leaked)}")


class PartitionByAFieldTheReadDidNotAskForTest(_Base):
    """A grouped page partitions by the group field whether or not the caller asked to READ it.

    The per-group limit wraps the page query and partitions by the inner SELECT's columns. A
    board or grouped list names the columns it displays, and a lane field is not
    necessarily one of them (a kanban card rarely shows its own stage; personalised list
    columns can drop it) — so the inner SELECT carried no such column and Postgres refused
    the query with `column _inner.stage does not exist`. Only the field LIST decides it, so
    the same board worked or failed depending on which columns it happened to show.
    """

    async def _populate(self):
        company = await get_model("Company").filter().first()
        await get_model("OrmHub").create(
            [
                {"name": f"{reference}-{index}", "reference": reference, "company": company.id}
                for reference in ("alpha", "beta")
                for index in range(3)
            ]
        )

    def _hubs(self):
        return get_model("OrmHub").filter(reference__in=["alpha", "beta"]).with_fields("id", "name")

    async def test_a_scalar_group_field_outside_the_field_list(self):
        await self._populate()
        rows = await self._hubs().with_partition_limit(["reference"], 2).all()
        self.assertEqual(len(rows), 4, "two per lane, two lanes")

    async def test_the_flat_read_path_with_a_group_field_outside_the_field_list(self):
        """`fetch_model_data` answers a scalar page through `serialize_flat_rows` first."""
        from fullfinity.engine.utils import serialize_flat_rows

        await self._populate()
        query = self._hubs().with_partition_limit(["reference"], 2)
        flat = await serialize_flat_rows(query, get_model("OrmHub"), ["id", "name"])
        self.assertIsNotNone(flat, "the flat path declined — this test would prove nothing")
        self.assertEqual(len(flat), 4, "two per lane, two lanes")
        self.assertEqual({row.get("_partition_total") for row in flat}, {3})

    async def test_a_relation_group_field_outside_the_field_list(self):
        await self._populate()
        rows = await self._hubs().with_partition_limit(["company"], 2).all()
        self.assertEqual(len(rows), 2, "one company lane, limited to two")

    async def test_a_date_bucket_outside_the_field_list(self):
        from fullfinity.engine.Q import DateTrunc

        await self._populate()
        rows = await self._hubs().with_partition_limit([DateTrunc("month", "created_date")], 2).all()
        self.assertEqual(len(rows), 2, "every row was created this month")
