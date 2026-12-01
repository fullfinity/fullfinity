# SPDX-License-Identifier: Apache-2.0
"""Pivot groupings auto-derive into Organize-By checkbox facets.

A Pivot declares its groupings in row_fields/column_fields, but the browse
panel's Organize-By checkboxes come from the Search view's `type: group` facets,
matched by field AND identifier. The frontend seeds its active grouping straight
from row_fields (no identifier), so an undeclared pivot dimension degrades to a
generic "custom group" chip. `_auto_derive_pivot_group_facets` closes that trap:
it stamps identifiers on the pivot dims and mirrors them as group facets.

A DATE dimension mirrors onto ONE period-selectable facet for its field rather
than a pinned "<Field> (Month)" per bucket — the browse panel puts a period chip
on such a facet, so a pinned twin beside it would be a second row for the same
field that the user cannot re-bucket.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.action_builder import _auto_derive_pivot_group_facets


def _pivot(row_fields, column_fields=None):
    return [{"type": "Pivot", "arch": [{"row_fields": row_fields, "column_fields": column_fields or []}]}]


REGISTRY = {
    "date": {"description": "Date", "type": "Date"},
    "closed_on": {"description": "Closed On", "type": "Datetime"},
    "event_type": {"description": "Movement", "type": "Selection"},
}


class TestPivotGroupAutoDerive(TestCase):
    async def test_undeclared_date_dim_injects_ONE_period_selectable_facet(self):
        views = _pivot([{"field": "date", "interval": "month"}])
        search = {"arch": []}
        out = _auto_derive_pivot_group_facets(views, search, REGISTRY)

        # A matching group facet was injected...
        groups = [i for i in out["arch"] if i.get("type") == "group"]
        self.assertEqual(len(groups), 1)
        g = groups[0]
        # ...named BARE, which is what makes the client offer the period chip. A pinned
        # "date:month" here would put a frozen "Date (Month)" row in the browse panel
        # beside the selectable one, for the same field.
        self.assertEqual(g["name"], "date")
        self.assertEqual(g["description"], "Date")
        # The pivot's own period seeds which bucket the chip opens on.
        self.assertEqual(g["interval"], "month")

        # ...and the pivot dim was stamped with the SAME identifier, so the
        # frontend-seeded grouping matches the facet (checkbox, not chip).
        dim = views[0]["arch"][0]["row_fields"][0]
        self.assertEqual(dim["identifier"], g["identifier"])

    async def test_declared_bare_date_facet_gets_no_pinned_twin(self):
        # The shipped shape: a view declares one date grouping and its pivot buckets
        # that same field by month. Exactly one row belongs in the panel.
        views = _pivot([], [{"field": "date", "interval": "month"}])
        search = {
            "arch": [
                {
                    "type": "group",
                    "name": "date",
                    "description": "Created Date",
                    "identifier": "my_date",
                }
            ]
        }
        out = _auto_derive_pivot_group_facets(views, search, REGISTRY)

        groups = [i for i in out["arch"] if i.get("type") == "group"]
        self.assertEqual([g["identifier"] for g in groups], ["my_date"])
        self.assertEqual(views[0]["arch"][0]["column_fields"][0]["identifier"], "my_date")

    async def test_same_date_field_at_two_periods_keeps_a_pinned_facet(self):
        # One chip carries one period, so a second dimension asking for another
        # bucket cannot share it and still earns its own pinned facet.
        views = _pivot(
            [{"field": "date", "interval": "month"}],
            [{"field": "date", "interval": "year"}],
        )
        out = _auto_derive_pivot_group_facets(views, {"arch": []}, REGISTRY)

        groups = [i for i in out["arch"] if i.get("type") == "group"]
        self.assertEqual([g["name"] for g in groups], ["date", "date:year"])
        self.assertEqual(groups[1]["description"], "Date (Year)")

    async def test_two_date_fields_each_get_their_own_facet(self):
        views = _pivot(
            [{"field": "date", "interval": "month"}],
            [{"field": "closed_on", "interval": "day"}],
        )
        out = _auto_derive_pivot_group_facets(views, {"arch": []}, REGISTRY)

        groups = [i for i in out["arch"] if i.get("type") == "group"]
        self.assertEqual([g["name"] for g in groups], ["date", "closed_on"])
        self.assertEqual([g["interval"] for g in groups], ["month", "day"])

    async def test_declared_facet_is_reused_not_duplicated(self):
        views = _pivot([{"field": "date", "interval": "month"}])
        search = {
            "arch": [
                {"type": "group", "name": "date:month", "description": "Month", "identifier": "my_month"},
            ]
        }
        out = _auto_derive_pivot_group_facets(views, search, REGISTRY)

        groups = [i for i in out["arch"] if i.get("type") == "group"]
        self.assertEqual(len(groups), 1)  # no duplicate
        # The pivot dim adopts the developer-declared facet's identifier.
        self.assertEqual(views[0]["arch"][0]["row_fields"][0]["identifier"], "my_month")

    async def test_column_dims_also_covered(self):
        views = _pivot(
            [{"field": "date", "interval": "month"}],
            [{"field": "event_type"}],
        )
        out = _auto_derive_pivot_group_facets(views, {"arch": []}, REGISTRY)
        names = {i["name"] for i in out["arch"] if i.get("type") == "group"}
        self.assertIn("date", names)
        self.assertIn("event_type", names)

    async def test_non_date_dim_is_untouched_by_the_period_collapse(self):
        views = _pivot([{"field": "event_type"}])
        out = _auto_derive_pivot_group_facets(views, {"arch": []}, REGISTRY)
        groups = [i for i in out["arch"] if i.get("type") == "group"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["name"], "event_type")
        self.assertEqual(groups[0]["description"], "Movement")
        self.assertEqual(groups[0]["interval"], "")

    async def test_no_pivot_leaves_search_view_untouched(self):
        search = {"arch": [{"type": "filter", "identifier": "x"}]}
        out = _auto_derive_pivot_group_facets(
            [{"type": "List", "arch": []}], search, REGISTRY
        )
        self.assertTrue(out is search)
        self.assertEqual(len(out["arch"]), 1)

    async def test_no_search_view_is_synthesized_when_needed(self):
        views = _pivot([{"field": "date", "interval": "month"}])
        out = _auto_derive_pivot_group_facets(views, None, REGISTRY)
        self.assertIsNotNone(out)
        self.assertTrue(any(i.get("type") == "group" for i in out["arch"]))
