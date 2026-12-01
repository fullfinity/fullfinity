# SPDX-License-Identifier: Apache-2.0
"""No statement may expand one bind parameter per ROW — Postgres refuses past 32767.

The wire protocol carries the bind-parameter count as a signed 16-bit int, so a statement
carrying more than 32767 of them fails outright with
``InterfaceError: the number of query arguments cannot exceed 32767``. Three places used to
scale their placeholder count with the row count and hit it:

  * ``create()`` built one multi-row INSERT with a parameter per column per row, so a
    9-column model died at ~3600 records. An import, a data migration or a bulk API call
    would fail at a size no caller could predict from the API.
  * ``update()`` matched ids with ``IN ($4, $5, … $N)``.
  * every ``__in`` filter expanded one placeholder per element — which a relation PREFETCH
    reaches on its own, with no oversized argument from the caller, simply by prefetching
    over a large recordset.

The fixes are chunking (create) and array parameters (update, ``__in``). These tests pin
the behaviour at sizes that used to raise, and pin the IN→ANY rewrite's semantics, which is
the part a future refactor could silently get wrong.

Run: ./fullfinity-server -c config.yaml test --module core -k BindParamCeiling
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.models import (
    PG_MAX_BIND_PARAMS,
    _any_array_condition,
    _bind_param_chunk_size,
)
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


class BindParamCeilingUnitTest(TestCase):
    """The two helpers, in isolation — no database needed."""

    async def test_chunk_size_keeps_a_statement_under_the_ceiling(self):
        for params_per_row in (1, 3, 9, 40, 512):
            rows = _bind_param_chunk_size(params_per_row)
            self.assertLessEqual(
                rows * params_per_row,
                PG_MAX_BIND_PARAMS,
                f"{rows} rows x {params_per_row} params exceeds the protocol ceiling",
            )
            self.assertGreaterEqual(rows, 1)

    async def test_chunk_size_never_returns_zero(self):
        # A row wider than the whole budget cannot be split further; it must still be
        # attempted (and rejected by Postgres with a real error) rather than yielding a
        # zero-length chunk that would silently drop every record.
        self.assertEqual(_bind_param_chunk_size(PG_MAX_BIND_PARAMS + 1), 1)
        self.assertEqual(_bind_param_chunk_size(0), 1)
        self.assertEqual(_bind_param_chunk_size(-3), 1)

    async def test_in_and_not_in_map_to_any_and_all(self):
        # `x IN (...)` == `x = ANY(array)`, and `x NOT IN (...)` == `x <> ALL(array)` widened
        # to hold for a row with no value — a negative condition keeps an empty row, in SQL as
        # in memory and the browser. Getting this pair backwards inverts every exclusion
        # filter in the product, so it is pinned explicitly.
        self.assertEqual(_any_array_condition("t.id", "IN", 3), "t.id = ANY($3)")
        self.assertEqual(_any_array_condition("t.id", "NOT IN", 3),
                         "(t.id IS NULL OR t.id <> ALL($3))")
        self.assertEqual(_any_array_condition("t.id", "not in", 1),
                         "(t.id IS NULL OR t.id <> ALL($1))")


class BindParamCeilingTest(TestCase):
    """End to end, at sizes that used to raise InterfaceError."""

    # Comfortably past the old create() ceiling for a model of this width, while staying
    # small enough to keep the test quick.
    BULK = 6000

    async def _make_contacts(self, n, prefix):
        Contact = get_model("Contact")
        return await Contact.create(
            [{"name": f"{prefix}{i}", "email": f"{prefix}{i}@bind.test"} for i in range(n)]
        )

    async def test_bulk_create_past_the_old_ceiling(self):
        created = await self._make_contacts(self.BULK, "bindcreate")
        self.assertEqual(len(created), self.BULK)

        Contact = get_model("Contact")
        stored = await Contact.filter(Q(email__endswith="@bind.test")).count()
        self.assertEqual(stored, self.BULK, "every chunk must be committed, none dropped")

        # Chunking must not disturb caller order — result[i] still describes records[i].
        self.assertEqual(created[0].name, "bindcreate0")
        self.assertEqual(created[-1].name, f"bindcreate{self.BULK - 1}")

        # ...and every row must be distinct (a mis-sliced chunk would repeat values).
        self.assertEqual(len({c.id for c in created}), self.BULK)
        self.assertEqual(len({c.name for c in created}), self.BULK)

    async def test_bulk_update_past_the_old_ceiling(self):
        Contact = get_model("Contact")
        created = await self._make_contacts(self.BULK, "bindupdate")

        await Contact.update(list(created), city="Bulk Touched")

        touched = await Contact.filter(
            Q(email__endswith="@bind.test") & Q(city="Bulk Touched")
        ).count()
        self.assertEqual(touched, self.BULK)

    async def test_in_filter_past_the_old_ceiling(self):
        Contact = get_model("Contact")
        created = await self._make_contacts(200, "bindfilter")
        real_ids = [c.id for c in created]

        # An id list far longer than the ceiling: the padding ids match nothing, so the
        # result is exactly the real ones. Before the array rewrite this raised.
        padded = real_ids + list(range(90_000_000, 90_000_000 + 40_000))
        found = await Contact.filter(Q(id__in=padded)).all()
        self.assertEqual({c.id for c in found}, set(real_ids))

    async def test_not_in_still_excludes_exactly(self):
        Contact = get_model("Contact")
        created = await self._make_contacts(20, "bindnotin")
        ids = [c.id for c in created]
        excluded, kept = ids[:5], ids[5:]

        rows = await Contact.filter(
            Q(email__endswith="@bind.test") & ~Q(id__in=excluded)
        ).all()
        self.assertEqual({c.id for c in rows}, set(kept))

    async def test_in_on_an_empty_list_selects_nothing(self):
        # `IN ()` is a syntax error, so this used to need a special case; `= ANY('{}')`
        # is simply false, and `<> ALL('{}')` simply true.
        Contact = get_model("Contact")
        created = await self._make_contacts(5, "bindempty")

        self.assertEqual(await Contact.filter(Q(id__in=[])).count(), 0)

        kept = await Contact.filter(Q(email__endswith="@bind.test") & ~Q(id__in=[])).all()
        self.assertEqual({c.id for c in kept}, {c.id for c in created})
