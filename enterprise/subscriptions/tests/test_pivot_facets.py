# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Integration: the MRR Movement pivot action's own grouping is exposed as an
Organize-By group facet with an identifier stamped onto the pivot row field, so
it renders as a checkbox rather than an orphan chip. Guards that
`_auto_derive_pivot_group_facets` fires against the REAL post-processed arch
(process_views must preserve row_fields/column_fields as dicts)."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.action_builder import get_action


class TestMrrPivotFacets(TestCase):
    async def test_pivot_row_field_becomes_group_facet(self):
        action = await get_action(identifier="subscription_mrr_movement_action")

        pivot = next((v for v in action["views"] if v.get("type") == "Pivot"), None)
        self.assertIsNotNone(pivot, "MRR movement action should expose a Pivot view")

        node = pivot["arch"][0]
        row = next((d for d in node.get("row_fields", []) if d.get("field") == "date"), None)
        self.assertIsNotNone(row, "pivot should group rows by date")
        # The engine stamped an identifier onto the pivot dimension...
        self.assertTrue(row.get("identifier"), "row field must be stamped with an identifier")

        # ...and the search view carries a matching group facet (same field+identifier),
        # so the frontend renders it as a checked checkbox, not a custom-group chip.
        search = action.get("search_view") or {}
        groups = [g for g in (search.get("arch") or []) if g.get("type") == "group"]
        match = next(
            (g for g in groups if (g.get("name") or "").split(":")[0] == "date"
             and g.get("identifier") == row["identifier"]),
            None,
        )
        self.assertIsNotNone(
            match, "a date group facet matching the stamped row identifier must exist"
        )
