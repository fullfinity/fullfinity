# SPDX-License-Identifier: Apache-2.0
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

    async def test_child_contact_inherits_commercial_flags(self):
        """A child contact mirrors its related company's customer/vendor status."""
        Contact = get_model("Contact")

        company = await Contact.create(
            name="Acme Corp", entity_type="Company", is_customer=True, is_vendor=False
        )
        person = await Contact.create(
            name="Jane at Acme", entity_type="Person", parent=company
        )

        # Child reflects the company, not its own (unset) intent.
        self.assertTrue(person.is_customer)
        self.assertFalse(person.is_vendor)

    async def test_commercial_flag_change_propagates_to_children(self):
        """Toggling a company's flags cascades to every contact under it (self-referential)."""
        Contact = get_model("Contact")

        company = await Contact.create(name="Globex", entity_type="Company", is_customer=False)
        p1 = await Contact.create(name="P1", entity_type="Person", parent=company)
        p2 = await Contact.create(name="P2", entity_type="Person", parent=company)

        self.assertFalse(p1.is_customer)
        self.assertFalse(p2.is_customer)

        # Flip the company on — children must follow via the dependency cascade.
        await company.update(is_customer=True, is_vendor=True)

        p1 = await Contact.filter(id=p1.id).first()
        p2 = await Contact.filter(id=p2.id).first()
        self.assertTrue(p1.is_customer)
        self.assertTrue(p1.is_vendor)
        self.assertTrue(p2.is_customer)
        self.assertTrue(p2.is_vendor)

    async def test_commercial_flag_filter_matches_children(self):
        """Q(is_customer=True) finds contacts under a customer company, not just the company."""
        Contact = get_model("Contact")

        company = await Contact.create(name="Initech", entity_type="Company", is_customer=True)
        person = await Contact.create(name="Peter", entity_type="Person", parent=company)

        customer_ids = {c.id for c in await Contact.filter(is_customer=True).all()}
        self.assertIn(company.id, customer_ids)
        self.assertIn(person.id, customer_ids)

    async def test_top_level_contact_keeps_own_flag(self):
        """A parentless contact's effective flag equals its own intent and is editable."""
        Contact = get_model("Contact")

        contact = await Contact.create(name="Standalone", is_customer=True)
        self.assertTrue(contact.is_customer)

        await contact.update(is_customer=False)
        contact = await Contact.filter(id=contact.id).first()
        self.assertFalse(contact.is_customer)

    async def test_contact_categories_m2m(self):
        """Test assigning M2M categories to a contact."""
        Contact = get_model("Contact")
        ContactCategory = get_model("ContactCategory")

        cat1 = await ContactCategory.create(name="VIP Test")
        cat2 = await ContactCategory.create(name="Premium Test")

        contact = await Contact.create(name="Categorized Contact")
        await contact.update(categories=[["link", cat1.id], ["link", cat2.id]])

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


class TestContactMailRecipients(TestCase):
    """Who a document addressed to a contact is actually emailed to.

    A company row routinely carries no email of its own — an address belongs to a
    human — so a quotation billed to one used to fail with "No email recipients
    found" while the contact person underneath it held the address all along.
    """

    async def test_contact_with_its_own_email_is_the_recipient(self):
        Contact = get_model("Contact")
        person = await Contact.create(name="Solo Trader", entity_type="Person", email="solo@example.com")

        recipient = await person[0].resolve_mail_recipient()

        self.assertEqual(recipient.id, person[0].id)

    async def test_company_without_an_email_resolves_to_its_person(self):
        Contact = get_model("Contact")
        company = await Contact.create(name="Mailless Corp", entity_type="Company")
        person = await Contact.create(
            name="Buyer", entity_type="Person", parent=company[0].id, email="buyer@example.com"
        )

        recipient = await company[0].resolve_mail_recipient()

        self.assertEqual(recipient.id, person[0].id)
        self.assertEqual(recipient.email, "buyer@example.com")

    async def test_company_with_its_own_email_keeps_it(self):
        """Its own address wins — the people underneath are the fallback, not an addition."""
        Contact = get_model("Contact")
        company = await Contact.create(
            name="Reachable Corp", entity_type="Company", email="hello@example.com"
        )
        await Contact.create(
            name="Someone", entity_type="Person", parent=company[0].id, email="someone@example.com"
        )

        recipient = await company[0].resolve_mail_recipient()

        self.assertEqual(recipient.id, company[0].id)

    async def test_one_person_not_the_whole_staff(self):
        """A company's contacts are not a mailing list — the earliest with an address."""
        Contact = get_model("Contact")
        company = await Contact.create(name="Crowded Corp", entity_type="Company")
        first = await Contact.create(
            name="First Contact", entity_type="Person", parent=company[0].id, email="first@example.com"
        )
        await Contact.create(
            name="Second Contact", entity_type="Person", parent=company[0].id, email="second@example.com"
        )

        recipient = await company[0].resolve_mail_recipient()

        self.assertEqual(recipient.id, first[0].id)

    async def test_addresses_are_not_recipients(self):
        """A delivery address is a place; its email is for couriers, not the customer."""
        Contact = get_model("Contact")
        company = await Contact.create(name="Warehouse Corp", entity_type="Company")
        await Contact.create(
            name="Depot", entity_type="Address", parent=company[0].id, email="depot@example.com"
        )

        self.assertIsNone(await company[0].resolve_mail_recipient())

    async def test_nobody_reachable_returns_nothing(self):
        """The caller decides whether that is an error or a silent skip."""
        Contact = get_model("Contact")
        company = await Contact.create(name="Unreachable Corp", entity_type="Company")
        await Contact.create(name="Quiet Person", entity_type="Person", parent=company[0].id)

        self.assertIsNone(await company[0].resolve_mail_recipient())
        self.assertEqual(await company[0].send_message_contacts(), [])


class TestArchiveCascade(TestCase):
    """Archiving a contact takes its people and addresses with it, and gives them back."""

    async def _tree(self, prefix):
        Contact = get_model("Contact")
        company = await Contact.create(name=f"{prefix} Corp", entity_type="Company", is_customer=True)
        person = await Contact.create(name=f"{prefix} Person", entity_type="Person", parent=company[0].id)
        depot = await Contact.create(name=f"{prefix} Depot", entity_type="Address", parent=company[0].id)
        # A level deeper: the person's own site, to prove the cascade doesn't stop at one.
        site = await Contact.create(name=f"{prefix} Site", entity_type="Address", parent=person[0].id)
        return company[0], person[0], depot[0], site[0]

    async def _active(self, record):
        Contact = get_model("Contact")
        return (await Contact.filter(id=record.id).include_archived().first()).active

    async def test_archiving_a_company_archives_its_people_and_addresses(self):
        company, person, depot, site = await self._tree("Archive")

        await company.update(active=False)

        for record in (person, depot, site):
            self.assertFalse(await self._active(record), f"{record.name} was left active")

    async def test_unarchiving_brings_them_back(self):
        company, person, depot, site = await self._tree("Restore")
        await company.update(active=False)

        await company.update(active=True)

        for record in (person, depot, site):
            self.assertTrue(await self._active(record), f"{record.name} was left archived")

    async def test_archiving_a_person_leaves_the_company_alone(self):
        """The cascade runs down the tree, never up."""
        company, person, _depot, site = await self._tree("Downward")

        await person.update(active=False)

        self.assertFalse(await self._active(site))    # the person's own address follows
        self.assertTrue(await self._active(company))  # the company does not
