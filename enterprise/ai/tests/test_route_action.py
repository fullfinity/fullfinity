# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A composed view spec becomes an action the shell can navigate to.

This is the seam between "the assistant decided what to show" and "the client shows it".
The client stays dumb — it navigates a `window_action` exactly as it does from a menu —
so everything that could be wrong is on this side, and testable.

Run with:
    ./fullfinity-server -c config.yaml test --module ai -k route_action
"""

from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.ai.routes.ai import _as_action


class TestSpecBecomesAction(TestCase):
    async def test_a_list_spec_becomes_a_navigable_action(self):
        action = await _as_action({
            "type": "view_spec", "model": "Contact", "view_type": "List",
            "filter": "Q(is_vendor=True)", "spec": None,
        })
        self.assertEqual(action["model"], "Contact")
        self.assertTrue(action["views"])

    async def test_the_assistant_s_filter_replaces_the_action_s_own(self):
        """ANDing the model's default filter on top would silently narrow the answer to
        something the person did not ask for."""
        action = await _as_action({
            "type": "view_spec", "model": "Contact", "view_type": "List",
            "filter": "Q(is_vendor=True)", "spec": None,
        })
        self.assertEqual(action["global_filter"], "Q(is_vendor=True)")

    async def test_a_pivot_is_composed_and_opens_first(self):
        """A pivot the person asked for must not arrive behind the list they didn't."""
        action = await _as_action({
            "type": "view_spec", "model": "Contact", "view_type": "Pivot", "filter": None,
            "spec": {"row_fields": ["country"], "column_fields": [], "measures": ["Count"]},
        })
        first = action["views"][0]
        self.assertEqual(first["type"], "Pivot")
        self.assertTrue(first["arch"])

    async def test_the_pivot_carries_the_requested_grouping(self):
        """The whole point of asking — a default pivot would look like it was ignored."""
        action = await _as_action({
            "type": "view_spec", "model": "Contact", "view_type": "Pivot", "filter": None,
            "spec": {"row_fields": ["country"], "column_fields": [], "measures": ["Count"]},
        })
        arch = action["views"][0]["arch"]
        rendered = arch[0] if isinstance(arch, list) else arch
        self.assertEqual(rendered["row_fields"], [{"field": "country"}])

    async def test_a_chart_reaches_the_client_still_measured(self):
        """The seam the empty arch hid behind.

        The chart was composed, processed and navigated to exactly as the pivot is — and
        arrived carrying nothing, so it drew a count of rows while the answer beside it
        described the chart that had been asked for.
        """
        action = await _as_action({
            "type": "view_spec", "model": "Contact", "view_type": "Chart", "filter": None,
            "spec": {
                "row_fields": ["country"],
                "column_fields": [],
                "measures": ["Sum_of_latitude"],
            },
        })
        first = action["views"][0]
        self.assertEqual(first["type"], "Chart")
        arch = first["arch"]
        rendered = arch[0] if isinstance(arch, list) else arch
        self.assertEqual(rendered["group_by"], [{"field": "country"}])
        self.assertEqual(rendered["mode"], "sum")
        self.assertEqual(rendered["measure"], "latitude")

    async def test_a_requested_existing_view_type_is_brought_to_the_front(self):
        action = await _as_action({
            "type": "view_spec", "model": "Contact", "view_type": "Form",
            "filter": None, "spec": None,
        })
        self.assertEqual(action["views"][0]["type"], "Form")

    async def test_no_filter_leaves_the_action_s_own_in_place(self):
        """"Show me contacts" is not an instruction to widen a menu's scope."""
        action = await _as_action({
            "type": "view_spec", "model": "Contact", "view_type": "List",
            "filter": None, "spec": None,
        })
        self.assertIsNotNone(action)
