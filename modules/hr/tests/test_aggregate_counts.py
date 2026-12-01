# SPDX-License-Identifier: Apache-2.0
"""`aggregate=` fields end to end, on two real declarations.

`Department.member_count` and `JobPosition.employee_count` were computes that fetched
every employee row to call `len()` on the result. They are now `Count("employees")`,
which resolves in the query.

What matters here is that the value is RIGHT, and that it tracks its relation — a
statistic that is correct only until someone hires is worse than one that is obviously
broken, because nothing about a stale number looks wrong.

Run: ./fullfinity-server -c config.yaml test --module hr -k AggregateCount
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class AggregateCountTest(TestCase):
    async def _department(self, name="Aggregates"):
        Department = get_model("Department")
        return await Department.create(name=name)

    async def _employee(self, department=None, job_position=None, name="Tester"):
        Employee = get_model("Employee")
        vals = {"name": name}
        if department is not None:
            vals["department"] = department.id
        if job_position is not None:
            vals["job_position"] = job_position.id
        return await Employee.create(**vals)

    async def test_count_matches_the_children(self):
        department = await self._department()
        for i in range(3):
            await self._employee(department=department, name=f"emp-{i}")

        Department = get_model("Department")
        fetched = await Department.filter(id=department.id).first()
        self.assertEqual(fetched.member_count, 3)

    async def test_an_empty_relation_counts_zero_rather_than_none(self):
        """A parent with no children gets no row back from a grouped query. That is the
        ordinary case, not a missing value — a count of nothing is 0, and a None here
        would reach the UI as an empty cell and any arithmetic as a TypeError."""
        department = await self._department(name="Empty")
        Department = get_model("Department")
        fetched = await Department.filter(id=department.id).first()
        self.assertEqual(fetched.member_count, 0)

    async def test_the_count_follows_a_new_child(self):
        department = await self._department(name="Growing")
        Department = get_model("Department")

        first = await Department.filter(id=department.id).first()
        self.assertEqual(first.member_count, 0)

        await self._employee(department=department, name="new-hire")

        again = await Department.filter(id=department.id).first()
        self.assertEqual(
            again.member_count,
            1,
            "the aggregate did not pick up a child added after the first read",
        )

    async def test_two_parents_are_counted_independently_in_one_page(self):
        """The whole point of a grouped query is that a PAGE of parents is answered at
        once. A per-parent mix-up (or one parent's row applied to all) only shows up
        with more than one parent and different counts."""
        one = await self._department(name="One")
        two = await self._department(name="Two")
        await self._employee(department=one, name="a")
        await self._employee(department=two, name="b")
        await self._employee(department=two, name="c")

        Department = get_model("Department")
        rows = await Department.filter(id__in=[one.id, two.id]).all()
        counts = {row.id: row.member_count for row in rows}

        self.assertEqual(counts[one.id], 1)
        self.assertEqual(counts[two.id], 2)

    async def test_a_second_model_aggregating_the_same_child_model(self):
        """Employee is counted by BOTH Department and JobPosition, through different
        foreign keys. Each must group by its own."""
        JobPosition = get_model("JobPosition")
        department = await self._department(name="Shared")
        position = await JobPosition.create(name="Engineer")

        await self._employee(department=department, job_position=position, name="both")
        await self._employee(department=department, name="dept-only")

        fetched_position = await JobPosition.filter(id=position.id).first()
        fetched_department = await get_model("Department").filter(id=department.id).first()

        self.assertEqual(fetched_position.employee_count, 1)
        self.assertEqual(fetched_department.member_count, 2)
