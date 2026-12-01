# SPDX-License-Identifier: Apache-2.0
"""Pivot row/column split + the bare grand-total case.

`build_pivot_tree` splits a flat list of group dimensions into rows and columns
by `row_field_count`. Two behaviours are load-bearing for the Browse panel's
Organize-By checkboxes:

* An explicit `row_field_count` of 0 means "no row fields" — every remaining
  dimension is a column (or, with no dimensions at all, a bare grand total).
  A missing (None) count still falls back to all-rows. The old `count or len(...)`
  wrongly treated 0 as unset, promoting a lone column dimension into a row — the
  bug behind "clearing every Organize-By option still groups the pivot by rows".
* With no dimensions at all the tree is just the grand total: rows [], columns [],
  totals keyed `_total_<measure>` — the state reached when the user clears every
  grouping.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.api.api import build_pivot_tree


REGISTRY = {"amount": {"type": "Float"}, "date": {"type": "Date"}}


class TestPivotGrandTotal(TestCase):
    async def test_split_no_dimensions_yields_grand_total(self):
        # One global-aggregate row (what an empty-group_fields pivot query returns).
        instances = [{"Count": 31, "_pivot_cnt": 31, "Sum_of_amount": 827900.0}]
        tree = await build_pivot_tree(
            instances,
            group_fields=[],
            group_by_fields=[],
            measures=["Sum_of_amount", "Count"],
            row_field_count=0,
            model_registry=REGISTRY,
        )
        self.assertEqual(tree["rows"], [])
        self.assertEqual(tree["columns"], [])
        self.assertEqual(tree["totals"]["_total_Count"], 31)
        self.assertEqual(tree["totals"]["_total_Sum_of_amount"], 827900.0)

    async def test_split_row_field_count_zero_makes_dimension_a_column(self):
        # A single date dimension with row_field_count 0 must render as a COLUMN,
        # not a row (the reported bug promoted it to rows via `0 or len(...)`).
        instances = [
            {"date_month": "2026-04", "Count": 2, "_pivot_cnt": 2},
            {"date_month": "2025-08", "Count": 1, "_pivot_cnt": 1},
        ]
        tree = await build_pivot_tree(
            instances,
            group_fields=[{"field": "date", "interval": "month"}],
            group_by_fields=["date_month"],
            measures=["Count"],
            row_field_count=0,
            model_registry=REGISTRY,
        )
        self.assertEqual(tree["rows"], [])  # no ROW grouping
        self.assertEqual({c["label"] for c in tree["columns"]}, {"2026-04", "2025-08"})
        self.assertEqual(tree["column_fields"], [{"field": "date", "interval": "month"}])

    async def test_split_none_row_field_count_falls_back_to_all_rows(self):
        # Backward compatible: a missing count still means every dimension is a row.
        instances = [
            {"date_month": "2026-04", "Count": 2, "_pivot_cnt": 2},
            {"date_month": "2025-08", "Count": 1, "_pivot_cnt": 1},
        ]
        tree = await build_pivot_tree(
            instances,
            group_fields=[{"field": "date", "interval": "month"}],
            group_by_fields=["date_month"],
            measures=["Count"],
            row_field_count=None,
            model_registry=REGISTRY,
        )
        self.assertEqual({r["label"] for r in tree["rows"]}, {"2026-04", "2025-08"})
        self.assertEqual(tree["columns"], [])  # dimension went to ROWS


class TestPivotMonthsInTimeOrder(TestCase):
    """Months read in time order, rows and columns alike — not alphabetically.

    The rows arrive already ordered by the grouped DATE (fetch_model_data sorts before the
    buckets become labels). The builder used to re-sort them by their LABEL, so an MRR movement
    pivot read Aug 2026, Nov 2026, Oct 2026.
    """

    INSTANCES = [
        {"date_month": "Aug 2026", "Count": 1, "_pivot_cnt": 1},
        {"date_month": "Oct 2026", "Count": 2, "_pivot_cnt": 2},
        {"date_month": "Nov 2026", "Count": 3, "_pivot_cnt": 3},
        {"date_month": None, "Count": 4, "_pivot_cnt": 4},
    ]

    async def _tree(self, row_field_count):
        return await build_pivot_tree(
            [dict(i) for i in self.INSTANCES],
            group_fields=[{"field": "date", "interval": "month"}],
            group_by_fields=["date_month"],
            measures=["Count"],
            row_field_count=row_field_count,
            model_registry=REGISTRY,
        )

    async def test_rows_keep_time_order_with_blank_last(self):
        tree = await self._tree(1)
        self.assertEqual([r["key"] for r in tree["rows"]], ["Aug 2026", "Oct 2026", "Nov 2026", None])

    async def test_columns_keep_time_order_with_blank_last(self):
        tree = await self._tree(0)
        labels = [c["label"] for c in tree["columns"]]
        self.assertEqual(labels[:3], ["Aug 2026", "Oct 2026", "Nov 2026"])
