"""
Tests for Contact model business rules.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module core -k test_contact
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestContactBusinessRules(TestCase):
    """Test Contact model business logic, constraints, and computed fields."""

    async def test_contact_entity_type_default(self):
        """Test that entity_type defaults to Company."""
        Contact = get_model("Contact")
        contact = await Contact.create(name="New Company")
        self.assertEqual(contact.entity_type, "Company")

    async def test_create_person_under_company(self):
        """Test creating a Person type contact under a Company parent."""
        Contact = get_model("Contact")

        company = await Contact.create(name="Parent Corp", entity_type="Company")
        person = await Contact.create(
            name="John Doe",
            entity_type="Person",
            parent=company,
            job_position="Manager",
        )

        self.assertEqual(person.entity_type, "Person")
        await person.fetch_related("parent")
        self.assertEqual(person.parent.id, company.id)
        self.assertEqual(person.job_position, "Manager")

    async def test_contact_required_name(self):
        """Test that name is required — DB constraint rejects nameless contacts."""
        Contact = get_model("Contact")

        with self.assertRaises(Exception):
            await Contact.create(email="noname@example.com")

    async def test_is_customer_and_vendor_simultaneously(self):
        """Test that a contact can be both customer and vendor at the same time."""
        Contact = get_model("Contact")

        contact = await Contact.create(
            name="Dual Role Contact",
            is_customer=True,
            is_vendor=True,
        )

        self.assertTrue(contact.is_customer)
        self.assertTrue(contact.is_vendor)

    async def test_contact_categories_m2m(self):
        """Test assigning M2M categories to a contact."""
        Contact = get_model("Contact")
        ContactCategory = get_model("ContactCategory")

        cat1 = await ContactCategory.create(name="VIP Test")
        cat2 = await ContactCategory.create(name="Premium Test")

        contact = await Contact.create(name="Categorized Contact")
        await contact.update(categories=[["L", cat1.id], ["L", cat2.id]])

        await contact.fetch_related("categories")
        self.assertEqual(len(contact.categories), 2)
        category_ids = {c.id for c in contact.categories}
        self.assertIn(cat1.id, category_ids)
        self.assertIn(cat2.id, category_ids)

    async def test_contact_address_hierarchy(self):
        """Test that a child Person contact under a Company inherits the parent relationship."""
        Contact = get_model("Contact")

        company = await Contact.create(
            name="HQ Company",
            entity_type="Company",
            street="100 Corporate Blvd",
            city="San Francisco",
        )
        person = await Contact.create(
            name="Employee",
            entity_type="Person",
            parent=company,
        )

        await person.fetch_related("parent")
        self.assertEqual(person.parent.name, "HQ Company")

    async def test_contact_search_by_name_case_insensitive(self):
        """Test icontains search works across entity types."""
        Contact = get_model("Contact")

        await Contact.create(name="UniqueTestCaseInsensitive789")

        results = await Contact.filter(name__icontains="uniquetestcaseinsensitive789").all()
        self.assertGreaterEqual(len(results), 1)
        self.assertIn("UniqueTestCaseInsensitive789", results[0].name)

    async def test_contact_formatted_address(self):
        """Test formatted_address computed field combines address components."""
        Contact = get_model("Contact")

        contact = await Contact.create(
            name="Address Test Corp",
            street="123 Main St",
            city="New York",
            zip="10001",
        )

        # formatted_address is a non-stored calculated field — await to hydrate it.
        formatted = await contact.formatted_address
        self.assertIn("123 Main St", formatted)
        self.assertIn("New York", formatted)
