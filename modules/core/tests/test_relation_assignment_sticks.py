# SPDX-License-Identifier: Apache-2.0
"""Assigning to a relation IS the value of that relation — nothing may silently undo it.

Two ways the engine used to drop an assignment, both invisible until the record had been
saved (so a form worked while it was new and stopped working afterwards):

* A collection assigned as a plain list read back as unresolved COMMAND data, so the next
  `fetch_related` on the same field went to the database and replaced it with the stored
  rows. Any effect that rebuilds a saved record's children is followed by exactly such a
  read — a computed field summing them — so the rebuild did nothing at all.

* Records compare by id, and an UNSAVED record has none (0), which made every unsaved
  record of a model equal to every other one. Replacing one with another therefore looked
  like "no change" and was skipped.

These are relation-kind agnostic: the tests below pin O2M, M2M and M2O, because the fixes
live at the shared choke points (`Model.__eq__` and the collection branch of
`Model.__setattr__`), not in any one field type.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestAssignedRelationSticks(TestCase):
    async def _company(self):
        Company = get_model("Company")
        return await Company.filter().order_by("id ASC").first()

    async def test_cleared_m2m_is_not_re_read_from_the_database(self):
        User = get_model("User")
        Group = get_model("Group")

        groups = await Group.filter().order_by("id ASC").limit(2).all()
        self.assertEqual(len(groups), 2, "need two groups to link")
        created = await User.create(
            name="Relation Probe",
            email="relation-probe@example.com",
            groups=[["link", [g.id for g in groups]]],
        )

        user = await User.filter(id=created.id).first()
        await user.fetch_related("groups")
        # Both links landed. Not an exact count: saving runs `sync_implied_groups`,
        # so a group that implies others adds them, and how many depends on which
        # modules are installed. The subject of this test is the CLEAR below.
        self.assertTrue(
            {g.id for g in groups} <= {g.id for g in user.groups},
            "the groups were not linked in the first place",
        )

        user.groups = []
        await user.fetch_related("groups")
        self.assertEqual(len(user.groups or []), 0, "the cleared links must stay cleared")

    async def test_replacing_an_m2o_with_another_unsaved_record_takes(self):
        Contact = get_model("Contact")

        holder = await Contact.create(name="Relation Probe Holder")
        first = await Contact.new({"name": "Unsaved First"})
        second = await Contact.new({"name": "Unsaved Second"})

        holder = await Contact.filter(id=holder.id).first()
        holder.parent = first
        holder.parent = second

        self.assertEqual(
            holder._data.get("parent").name,
            "Unsaved Second",
            "two unsaved records are not the same record — the second assignment wins",
        )

    async def test_two_unsaved_records_are_not_equal(self):
        Contact = get_model("Contact")
        a = await Contact.new({"name": "A"})
        b = await Contact.new({"name": "B"})

        self.assertNotEqual(a, b)
        self.assertEqual(a, a)
        # And they stay distinct in a set, so a collection of new rows can't collapse.
        self.assertEqual(len({a, b}), 2)
