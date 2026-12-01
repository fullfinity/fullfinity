# SPDX-License-Identifier: Apache-2.0
"""A bulk create must file each record's children under THAT record.

`Model.create([...])` collected relational commands into a per-field list, appending only
for the rows that actually carried the relation, then applied them back by INSTANCE
position:

    relational_data[field_name].append(commands)     # dense: only rows that have it
    ...
    if i < len(commands):
        await instance.save_related(field_name, ..., commands[i])   # indexed by position

Those two only line up when EVERY row supplies the relation. Create four orders where
rows 0 and 2 have lines and rows 1 and 3 do not, and the list holds two entries — so
row 0 got its own lines, row 1 got ROW 2's lines, and rows 2 and 3 got none. Silent
misfiling of child records under the wrong parent, with correct-looking totals on the
wrong documents.

This is the shape that hides: a bulk create where every row is uniform passes, and so does
every single-record create. It only appears when the payload is ragged, which is exactly
what an import or an API batch produces.

Run: ./fullfinity-server -c config.yaml test --module core -k BulkCreateRelationsAlign
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class BulkCreateRelationsAlignTest(TestCase):
    async def _contacts_with_ragged_children(self):
        """Rows 0 and 2 carry children; rows 1 and 3 do not."""
        Contact = get_model("Contact")
        rows = []
        for i in range(4):
            vals = {"name": f"ragged{i}", "email": f"ragged{i}@align.test"}
            if i % 2 == 0:
                vals["contacts"] = [
                    ["create", {"name": f"child-of-{i}-a", "email": f"c{i}a@align.test"}],
                    ["create", {"name": f"child-of-{i}-b", "email": f"c{i}b@align.test"}],
                ]
            rows.append(vals)
        return await Contact.create(rows)

    async def test_children_land_under_their_own_parent(self):
        created = await self._contacts_with_ragged_children()
        Contact = get_model("Contact")

        for index, parent in enumerate(created):
            children = await Contact.filter(parent=parent.id).all()
            names = sorted(c.name for c in children)
            if index % 2 == 0:
                self.assertEqual(
                    names,
                    [f"child-of-{index}-a", f"child-of-{index}-b"],
                    f"row {index} should hold its OWN children, got {names}",
                )
            else:
                self.assertEqual(
                    names, [], f"row {index} supplied no children but received {names}"
                )

    async def test_a_uniform_bulk_create_still_works(self):
        # The case that always passed — kept so a fix to the ragged case cannot regress it.
        Contact = get_model("Contact")
        created = await Contact.create([
            {
                "name": f"uniform{i}",
                "email": f"uniform{i}@align.test",
                "contacts": [["create", {"name": f"u{i}-child", "email": f"u{i}c@align.test"}]],
            }
            for i in range(3)
        ])
        for index, parent in enumerate(created):
            children = await Contact.filter(parent=parent.id).all()
            self.assertEqual([c.name for c in children], [f"u{index}-child"])

    async def test_only_the_last_row_carrying_children(self):
        # Worst case for a dense list: one entry at index 0, applied to instance 0, while
        # the row that actually asked for children is instance 2.
        Contact = get_model("Contact")
        created = await Contact.create([
            {"name": "tail0", "email": "tail0@align.test"},
            {"name": "tail1", "email": "tail1@align.test"},
            {
                "name": "tail2",
                "email": "tail2@align.test",
                "contacts": [["create", {"name": "tail2-child", "email": "t2c@align.test"}]],
            },
        ])
        self.assertEqual([c.name for c in await Contact.filter(parent=created[0].id).all()], [])
        self.assertEqual([c.name for c in await Contact.filter(parent=created[1].id).all()], [])
        self.assertEqual(
            [c.name for c in await Contact.filter(parent=created[2].id).all()], ["tail2-child"]
        )
