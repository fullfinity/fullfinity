# SPDX-License-Identifier: Apache-2.0
"""`with_fields()` always fetches the primary key, whether or not the caller asked for it.

Row identity, the identity map, prefetch grouping and hydration all key on `id`, and the
fetch reads `row["id"]` directly. A field list that omitted it therefore produced a valid
query that raised a bare `KeyError: 'id'` from inside the fetch — naming neither the model
nor the field list — and only when the query actually matched a row. A narrow read over an
empty table looked correct until real data arrived, which is exactly how it shipped.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k with_fields_includes_id
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestWithFieldsIncludesId(TestCase):
    async def setUp(self):
        Currency = get_model("Currency")
        self.currency = await Currency.filter().first()

    async def test_narrow_read_returns_usable_records(self):
        """A field list without `id` still fetches rows, and they carry their id."""
        Currency = get_model("Currency")
        rows = await Currency.filter(id=self.currency.id).with_fields("name").all()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].id, self.currency.id)

    async def test_id_is_selected_even_when_not_requested(self):
        """The query itself selects id — not merely tolerated downstream."""
        Currency = get_model("Currency")
        qs = Currency.filter().with_fields("name")
        self.assertIn("id", qs._selected_fields)

    async def test_narrow_read_with_skipped_computes_returns_rows(self):
        """The shape internal derivation reads use: scoped columns, no computed fields.

        This is the combination that failed — `.skip_calculated_fields().with_fields(...)`
        over a table that has rows.
        """
        Currency = get_model("Currency")
        rows = await (
            Currency.filter(id=self.currency.id)
            .skip_calculated_fields()
            .with_fields("name")
            .all()
        )
        self.assertEqual([row.id for row in rows], [self.currency.id])
