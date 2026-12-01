# SPDX-License-Identifier: Apache-2.0
"""A hierarchy chart shows totals along the tree, not just the leaves.

A dashboard treemap or sunburst of "headcount by department" groups employees by their
department — but the group-by only knows departments that have employees of their own.
`rollup_groups` adds the ancestors and sums up the chain, so "Sales" includes "Inside
Sales", and people placed on "Sales" itself stay visible as a "Sales" slice under it.

Run: ./fullfinity-server -c config.yaml test --module hr -k test_hierarchy_rollup
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.tree import rollup_groups


class HierarchyRollupTest(TestCase):
    async def test_headcount_rolls_up_the_department_tree(self):
        sfx = uuid.uuid4().hex[:6]
        Department = get_model("Department")
        Employee = get_model("Employee")
        sales = (await Department.create(name=f"Sales {sfx}"))[0]
        inside = (await Department.create(name=f"Inside Sales {sfx}", parent=sales.id))[0]
        field = (await Department.create(name=f"Field Sales {sfx}", parent=sales.id))[0]
        for name, dept in [("A", inside), ("B", inside), ("C", field), ("D", sales)]:
            await Employee.create(name=f"{name} {sfx}", department=dept.id)

        tree = await rollup_groups(
            "Employee", "department", filter_str=f"Q(name__icontains='{sfx}')", mode="count"
        )

        roots = [node for node in tree if node["name"] == f"Sales {sfx}"]
        self.assertEqual(len(roots), 1, f"tree={tree!r}")
        root = roots[0]
        self.assertEqual(root["value"], 4)
        children = {child["name"]: child["value"] for child in root["children"]}
        self.assertEqual(children[f"Inside Sales {sfx}"], 2)
        self.assertEqual(children[f"Field Sales {sfx}"], 1)
        # The one person placed on Sales itself is a slice of Sales, not lost.
        self.assertEqual(children[f"Sales {sfx}"], 1)

    async def test_a_relation_that_is_not_a_tree_is_refused(self):
        from fullfinity.engine.base import UserError

        with self.assertRaises(UserError):
            await rollup_groups("Employee", "company")
