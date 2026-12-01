# SPDX-License-Identifier: Apache-2.0
"""A group of records with no value is titled "None", never "undefined".

Grouping keys a row with no value as the string "undefined", and that key used to be the
group's title too — so every list and board grouped by an optional field (stage, owner, next
activity) showed the word "undefined" over its empty group. The key stays the id (the client
loads more of the group by it); only the title changes.
"""

from fullfinity.engine.api.api import group_data
from fullfinity.engine.testing import TestCase


class TestEmptyGroupTitle(TestCase):
    async def test_the_empty_group_is_titled_none(self):
        rows = [{"id": 1, "city": "Paris"}, {"id": 2, "city": None}]
        registry = {"city": {"type": "Char"}}
        groups = {g["id"]: g for g in group_data(rows, [{"field": "city"}], registry)}
        self.assertEqual(groups["Paris"]["title"], "Paris")
        self.assertIn("undefined", groups, "the empty group's id must stay stable for the client")
        self.assertEqual(groups["undefined"]["title"], "None")
        self.assertEqual([r["id"] for r in groups["undefined"]["items"]], [2])
