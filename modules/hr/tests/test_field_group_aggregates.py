# SPDX-License-Identifier: Apache-2.0
"""A field-level `groups=` gate has to hold on the AGGREGATE paths too.

`serialize()` omits a gated field from record output, which is what stops a colleague
pulling another employee's national id or date of birth through a plain query. But an
aggregate never builds a record: summing a gated Monetary hands back the amount, and
GROUPING BY a gated field returns its exact values as the group labels — the same leak
in summary clothing. Employee's private fields (`groups=["hr_manager"]`) are the real
fixture for it.

The gate has two halves, deliberately different:
  * a measure or a group-by dimension IS the request's subject -> refused (AccessError)
  * a per-group / footer aggregate or a stat card decorates a column serialize() already
    hides -> dropped, so the rest of the list still loads
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, AccessError
from fullfinity.engine.api.api import fetch_model_data, _measure_field_names
from fullfinity.engine.utils import unreadable_field_names
from datetime import date


class TestFieldGroupAggregates(TestCase):
    async def setUp(self):
        Employee = get_model("Employee")
        self.employee = await Employee.create(
            name="Aggregate Fixture",
            date_of_birth=date(1990, 5, 17),
            national_id="NID-AGG-1",
        )
        self.registry = {
            "date_of_birth": {"type": "Date"},
            "name": {"type": "Char"},
        }

    async def test_group_by_a_gated_field_is_refused(self):
        """Grouping by date_of_birth would return each employee's exact DOB as a label."""
        async with self.act_as_role("hr_user"):
            with self.assertRaises(AccessError):
                await fetch_model_data(
                    "Employee",
                    group_fields=[{"field": "date_of_birth"}],
                    measure="Count",
                    mode="count",
                    model_registry=self.registry,
                )

    async def test_pivot_measure_over_a_gated_field_is_refused(self):
        async with self.act_as_role("hr_user"):
            with self.assertRaises(AccessError):
                await fetch_model_data(
                    "Employee",
                    group_fields=[],
                    measure="Min_of_date_of_birth",
                    mode="pivot",
                    model_registry=self.registry,
                )

    async def test_scalar_measure_over_a_gated_field_is_refused(self):
        """The no-group KPI path (sum/avg/min/max over the whole set) is gated too."""
        async with self.act_as_role("hr_user"):
            with self.assertRaises(AccessError):
                await fetch_model_data(
                    "Employee",
                    measure="date_of_birth",
                    mode="min",
                    model_registry=self.registry,
                )

    async def test_manager_may_still_aggregate(self):
        """The gate restricts; it does not break the feature for who it is meant for."""
        async with self.act_as_role("hr_manager"):
            rows, _ = await fetch_model_data(
                "Employee",
                group_fields=[{"field": "date_of_birth"}],
                measure="Count",
                mode="count",
                model_registry=self.registry,
            )
            self.assertTrue(rows is not None)

    async def test_ungated_aggregate_is_unaffected(self):
        async with self.act_as_role("hr_user"):
            rows, _ = await fetch_model_data(
                "Employee",
                group_fields=[{"field": "name"}],
                measure="Count",
                mode="count",
                model_registry=self.registry,
            )
            self.assertTrue(rows is not None)

    async def test_gated_group_aggregate_is_dropped_not_refused(self):
        """A per-group total on a gated column must not fail the whole list."""
        async with self.act_as_role("hr_user"):
            rows, _ = await fetch_model_data(
                "Employee",
                group_fields=[{"field": "name"}],
                group_aggregates=[{"field": "date_of_birth", "type": "min"}],
                model_registry=self.registry,
            )
            self.assertTrue(rows is not None)

    async def test_unreadable_field_names_reports_only_gated_fields(self):
        Employee = get_model("Employee")
        async with self.act_as_role("hr_user"):
            blocked = unreadable_field_names(Employee, ["name", "date_of_birth", "national_id"])
            self.assertEqual(sorted(blocked), ["date_of_birth", "national_id"])
        async with self.act_as_role("hr_manager"):
            self.assertEqual(unreadable_field_names(Employee, ["date_of_birth"]), [])

    async def test_measure_field_names_parses_the_wire_format(self):
        # Pivot sends the aggregate as a prefix; Count names no field at all.
        self.assertEqual(
            _measure_field_names("Sum_of_salary,Count,Min_of_date_of_birth", "pivot"),
            ["salary", "date_of_birth"],
        )
        # The scalar modes send a bare field name.
        self.assertEqual(_measure_field_names("salary", "sum"), ["salary"])
        # A grouped count aggregates ids, so its measure names no field to gate.
        self.assertEqual(_measure_field_names("Count", "count"), [])
