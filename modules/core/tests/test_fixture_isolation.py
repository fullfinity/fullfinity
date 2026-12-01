# SPDX-License-Identifier: Apache-2.0
"""A test's write through a class fixture is gone for the next test.

A record setUpClass created lives on as an object on the test class. A test that writes
through it changes the object as well as the row; the savepoint restored only the row, and
the next write through the object (a setUp updating the same fixture) put it back into the
record cache with the old test's value — so a relation resolving to it read that value. It
surfaced as an invoice seeing its company's legal form as "LLC" while the database held
nothing, and only when another test in the class ran first.

The methods run in name order (the runner sorts them): `test_1` writes, `test_2` reads after
the rollback, through the object, through a fresh query and through a relation.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class FixtureIsolationTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        cls.company = (await get_model("Company").create(name="Fixture Isolation Co"))[0]
        # What `create()` returns, kept as it is — the shape most fixtures take. A RecordList
        # reports its model as `__class__`, which once hid it from the snapshot.
        cls.as_created = await get_model("Company").create(name="Fixture Isolation Created")
        cls.fixtures = {"companies": [cls.company]}

    async def setUp(self):
        # A write through the fixture in setUp is what put a stale object back in play.
        await self.company.update(phone="+1 555 0100")

    async def test_1_a_test_writes_through_the_fixture(self):
        await self.company.update(website="https://leaked.example", email="leak@example.com")
        await self.as_created.update(website="https://leaked-too.example")
        self.assertEqual(self.company.website, "https://leaked.example", "precondition: the write is visible")

    async def test_2_the_next_test_reads_what_setUpClass_left(self):
        self.assertFalse(self.company.website, "the fixture object kept the previous test's value")
        self.assertFalse(self.fixtures["companies"][0].email, "a fixture held in a container kept it too")
        self.assertFalse(self.as_created.website, "a fixture kept as create() returned it kept it too")
        self.assertEqual(self.company.phone, "+1 555 0100", "setUp's own write still applies")

        fresh = await get_model("Company").filter(id=self.company.id).first()
        self.assertFalse(fresh.website)

        contact = (await get_model("Contact").create(name="Isolation Contact", company=self.company.id))[0]
        contact = await get_model("Contact").filter(id=contact.id).first()
        await contact.fetch_related("company")
        self.assertFalse(contact.company.website, "a relation resolving to the fixture read the old value")
