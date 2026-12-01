# SPDX-License-Identifier: Apache-2.0
"""
Tests for Q expression OneToMany (reverse relation) traversal.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module core -k test_q_onetomany
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.Q import Q
from fullfinity.engine.base import get_model


class TestQOneToManyTraversal(TestCase):
    """Test Q expression filtering through OneToMany (reverse) relations."""

    async def setUp(self):
        """Create test data with parent-child contact relationships."""
        Contact = get_model("Contact")

        self.acme = await Contact.create(
            name="Acme Corporation",
            entity_type="Company",
            is_customer=True,
        )

        self.globex = await Contact.create(
            name="Globex Inc",
            entity_type="Company",
            is_customer=True,
        )

        # Create child contacts (employees) under Acme
        self.john = await Contact.create(
            name="John Smith",
            entity_type="Person",
            parent=self.acme,
            email="john@acme.com",
        )

        self.jane = await Contact.create(
            name="Jane Doe",
            entity_type="Person",
            parent=self.acme,
            email="jane@acme.com",
        )

        # Create child contact under Globex
        self.bob = await Contact.create(
            name="Bob Wilson",
            entity_type="Person",
            parent=self.globex,
            email="bob@globex.com",
        )

    async def test_filter_parent_by_child_name(self):
        """Test filtering parent contacts by child contact name using OneToMany traversal."""
        Contact = get_model("Contact")

        companies = await Contact.filter(contacts__name__icontains="John").all()

        company_ids = [c.id for c in companies]
        self.assertIn(self.acme.id, company_ids)
        self.assertNotIn(self.globex.id, company_ids)

    async def test_filter_with_q_object(self):
        """Test OneToMany traversal with Q objects and OR logic."""
        Contact = get_model("Contact")

        companies = await Contact.filter(
            Q(contacts__name__icontains="John") | Q(contacts__name__icontains="Jane")
        ).all()

        company_ids = [c.id for c in companies]
        self.assertIn(self.acme.id, company_ids)

    async def test_filter_combined_forward_and_reverse(self):
        """Test combining forward (ManyToOne) and reverse (OneToMany) traversal in a single query."""
        Contact = get_model("Contact")

        # Find Person contacts whose parent company has other children named "Jane"
        persons = await Contact.filter(entity_type="Person", parent__contacts__name__icontains="Jane").all()

        person_ids = [p.id for p in persons]

        # John and Jane are under Acme, and Acme has Jane as a child
        self.assertIn(self.john.id, person_ids)
        self.assertIn(self.jane.id, person_ids)
        # Bob is under Globex which has no Jane
        self.assertNotIn(self.bob.id, person_ids)


class TestQOneToManyCount(TestCase):
    """Test that OneToMany filters work with count() aggregation."""

    async def setUp(self):
        Contact = get_model("Contact")

        self.company1 = await Contact.create(
            name="Company With Children",
            entity_type="Company",
        )

        self.company2 = await Contact.create(
            name="Company Without Children",
            entity_type="Company",
        )

        await Contact.create(
            name="Child 1",
            entity_type="Person",
            parent=self.company1,
        )
        await Contact.create(
            name="Child 2",
            entity_type="Person",
            parent=self.company1,
        )

    async def test_count_with_onetomany_filter(self):
        """Test count() with OneToMany traversal."""
        Contact = get_model("Contact")

        count = await Contact.filter(entity_type="Company", contacts__name__icontains="Child").count()

        self.assertGreaterEqual(count, 1)
