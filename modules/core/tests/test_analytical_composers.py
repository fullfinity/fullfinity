# SPDX-License-Identifier: Apache-2.0
"""Pivot and Chart views composed on demand, for any model.

Form, List and Kanban already compose from the registry when no saved view exists; these
close the gap for the analytical types. Two things follow: every model gets a usable
default pivot with no hand-authored YAML, and a caller can ask for a specific one by
spec.

The validation tests matter most. A spec can come from somewhere untrusted — a URL, or a
language model naming fields — and a pivot that silently aggregates the wrong column is
indistinguishable from a correct one at a glance.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k analytical
"""

from fullfinity.engine.action_builder import construct_chart_view, construct_pivot_view
from fullfinity.engine.middleware import get_registry
from fullfinity.engine.testing import TestCase


class TestPivotComposition(TestCase):
    def _registry(self, model="Contact"):
        return get_registry(model)

    async def test_a_model_with_no_saved_pivot_still_gets_one(self):
        view, fields = await construct_pivot_view("Contact", self._registry("Contact"))
        self.assertEqual(view["type"], "Pivot")
        self.assertEqual(view["model"], "Contact")
        self.assertTrue(view["arch"][0]["measures"])

    async def test_default_rows_prefer_a_category_over_a_date(self):
        """A date as the first row makes one row per day, which is not a summary."""
        registry = self._registry("Contact")
        view, _ = await construct_pivot_view("Contact", registry)
        rows = view["arch"][0]["row_fields"]
        if rows:
            row_type = registry[rows[0]["field"]]["type"]
            self.assertNotIn(row_type, ("Date", "Datetime"))

    async def test_a_spec_is_honoured(self):
        view, fields = await construct_pivot_view(
            "Contact",
            self._registry("Contact"),
            {"row_fields": ["country"], "column_fields": [], "measures": ["Count"]},
        )
        self.assertEqual(view["arch"][0]["row_fields"], [{"field": "country"}])
        self.assertEqual(view["arch"][0]["measures"], ["Count"])

    async def test_a_date_column_keeps_its_interval(self):
        view, _ = await construct_pivot_view(
            "Contact",
            self._registry("Contact"),
            {
                "row_fields": ["country"],
                "column_fields": [{"field": "created_date", "interval": "month"}],
                "measures": ["Count"],
            },
        )
        self.assertEqual(view["arch"][0]["column_fields"][0]["interval"], "month")

    async def test_measured_and_grouped_fields_are_reported(self):
        """The caller fetches these; a measure whose field is missing returns empty cells."""
        _, fields = await construct_pivot_view(
            "Contact",
            self._registry("Contact"),
            {"row_fields": ["country"], "column_fields": [], "measures": ["Count"]},
        )
        self.assertIn("country", fields)


class TestPivotValidation(TestCase):
    def _registry(self):
        return get_registry("Contact")

    async def test_an_unknown_group_field_is_rejected(self):
        with self.assertRaises(ValueError):
            await construct_pivot_view(
                "Contact", self._registry(),
                {"row_fields": ["not_a_field"], "measures": ["Count"]},
            )

    async def test_a_field_that_cannot_group_is_rejected(self):
        """Free text has as many values as rows — grouping by it is not a summary."""
        with self.assertRaises(ValueError):
            await construct_pivot_view(
                "Contact", self._registry(),
                {"row_fields": ["name"], "measures": ["Count"]},
            )

    async def test_an_unknown_measure_is_rejected(self):
        with self.assertRaises(ValueError):
            await construct_pivot_view(
                "Contact", self._registry(),
                {"row_fields": ["country"], "measures": ["Sum_of_not_a_field"]},
            )

    async def test_an_unknown_aggregate_is_rejected(self):
        with self.assertRaises(ValueError):
            await construct_pivot_view(
                "Contact", self._registry(),
                {"row_fields": ["country"], "measures": ["Median_of_id"]},
            )

    async def test_a_non_stored_field_cannot_group(self):
        """There is no column to GROUP BY — the value only exists once a row is read.

        Left through, it doesn't degrade: it fails the whole query, so the answer is an
        error where a chart should be.
        """
        with self.assertRaises(ValueError):
            await construct_pivot_view(
                "Contact", self._registry(),
                {"row_fields": ["has_portal_account"], "measures": ["Count"]},
            )

    async def test_a_non_stored_field_cannot_be_measured(self):
        """Same reason on the other axis: nothing for SUM() to add up."""
        with self.assertRaises(ValueError):
            await construct_pivot_view(
                "AutomationRule", get_registry("AutomationRule"),
                {"row_fields": ["active"], "measures": ["Sum_of_logs_count"]},
            )

    async def test_a_chart_inherits_the_same_refusal(self):
        """The chart translates a validated spec — it must never be a way around the gate."""
        with self.assertRaises(ValueError):
            await construct_chart_view(
                "Contact", self._registry(),
                {"row_fields": ["has_portal_account"], "measures": ["Count"]},
            )

    async def test_the_error_names_what_is_available(self):
        """The caller — a person or a model correcting itself — needs the alternatives."""
        try:
            await construct_pivot_view(
                "Contact", self._registry(),
                {"row_fields": ["not_a_field"], "measures": ["Count"]},
            )
        except ValueError as e:
            self.assertIn("country", str(e))


class TestChartComposition(TestCase):
    async def test_chart_composes_over_the_same_spec(self):
        registry = get_registry("Contact")
        view, fields = await construct_chart_view(
            "Contact", registry,
            {"row_fields": ["country"], "column_fields": [], "measures": ["Count"]},
        )
        self.assertEqual(view["type"], "Chart")
        self.assertIn("country", fields)

    async def test_the_grouping_reaches_the_arch_the_renderer_reads(self):
        """A chart reads `group_by`, not the pivot's `row_fields`.

        Emitting the pivot's shape — or nothing at all — leaves the renderer with no
        grouping and no measure, counting rows: a chart that answers a question nobody
        asked, while the reply beside it describes the one that was.
        """
        view, _ = await construct_chart_view(
            "Contact", get_registry("Contact"),
            {"row_fields": ["country"], "column_fields": [], "measures": ["Count"]},
        )
        self.assertEqual(view["arch"][0]["group_by"], [{"field": "country"}])

    async def test_count_is_a_mode_with_no_field_behind_it(self):
        view, _ = await construct_chart_view(
            "Contact", get_registry("Contact"),
            {"row_fields": ["country"], "column_fields": [], "measures": ["Count"]},
        )
        self.assertEqual(view["arch"][0]["mode"], "count")
        self.assertNotIn("measure", view["arch"][0])

    async def test_a_measure_becomes_the_mode_and_the_field_it_measures(self):
        """"By amount, not by units" is the whole point of asking for a measure."""
        view, _ = await construct_chart_view(
            "Contact", get_registry("Contact"),
            {"row_fields": ["country"], "column_fields": [], "measures": ["Sum_of_latitude"]},
        )
        self.assertEqual(view["arch"][0]["mode"], "sum")
        self.assertEqual(view["arch"][0]["measure"], "latitude")

    async def test_every_aggregate_maps_to_a_mode_the_renderer_offers(self):
        for aggregate, mode in (("Average", "average"), ("Min", "min"), ("Max", "max")):
            view, _ = await construct_chart_view(
                "Contact", get_registry("Contact"),
                {"row_fields": ["country"], "measures": [f"{aggregate}_of_latitude"]},
            )
            self.assertEqual(view["arch"][0]["mode"], mode)

    async def test_only_the_first_measure_survives_because_a_chart_draws_one(self):
        view, _ = await construct_chart_view(
            "Contact", get_registry("Contact"),
            {"row_fields": ["country"], "measures": ["Sum_of_latitude", "Sum_of_longitude"]},
        )
        self.assertEqual(view["arch"][0]["measure"], "latitude")

    async def test_both_pivot_axes_flatten_onto_the_charts_one(self):
        """A chart's second dimension is a legend, not a dimension it loses."""
        view, _ = await construct_chart_view(
            "Contact", get_registry("Contact"),
            {
                "row_fields": ["country"],
                "column_fields": [{"field": "created_date", "interval": "month"}],
                "measures": ["Count"],
            },
        )
        self.assertEqual(
            view["arch"][0]["group_by"],
            [{"field": "country"}, {"field": "created_date", "interval": "month"}],
        )

    async def test_the_chart_type_is_carried_and_checked(self):
        """A composer that cannot say which chart it wants gets a donut for everything —
        fine for a few parts of a whole, unreadable as a ring of eighteen products."""
        view, _ = await construct_chart_view(
            "Contact", get_registry("Contact"),
            {"row_fields": ["country"], "measures": ["Count"], "chart_type": "bar"},
        )
        self.assertEqual(view["arch"][0]["chart_type"], "bar")

    async def test_an_unknown_chart_type_is_refused_with_the_alternatives(self):
        try:
            await construct_chart_view(
                "Contact", get_registry("Contact"),
                {"row_fields": ["country"], "measures": ["Count"], "chart_type": "pie"},
            )
            self.fail("expected a refusal")
        except ValueError as e:
            self.assertIn("donut", str(e))

    async def test_no_chart_type_leaves_the_renderer_its_default(self):
        view, _ = await construct_chart_view(
            "Contact", get_registry("Contact"),
            {"row_fields": ["country"], "measures": ["Count"]},
        )
        self.assertNotIn("chart_type", view["arch"][0])

    async def test_chart_validates_the_spec_too(self):
        """One validation path, so a spec cannot be valid for one view type and not the other."""
        with self.assertRaises(ValueError):
            await construct_chart_view(
                "Contact", get_registry("Contact"),
                {"row_fields": ["not_a_field"], "measures": ["Count"]},
            )
