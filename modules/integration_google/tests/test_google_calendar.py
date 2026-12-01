# SPDX-License-Identifier: Apache-2.0
"""
Tests for the Google Calendar integration.

This module is mostly aiohttp glue against the Google Calendar API. The one
piece of pure, network-free business logic is `resolve_attendees`, which maps
Google event attendees onto local Contact records (reusing an existing contact
by email, creating one otherwise, and falling back to the email as the name
when Google reports "No Name"). That is what is covered here.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module integration_google
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class ResolveAttendeesTest(TestCase):
    """GoogleCalendar.resolve_attendees (mixed into Meeting via __inherit__)."""

    async def test_existing_contact_is_reused(self):
        Contact = get_model("Contact")
        Meeting = get_model("Meeting")

        existing = await Contact.create(name="Alice", email="alice.gcal@example.com")

        result = await Meeting.resolve_attendees([{"name": "Alice", "email": "alice.gcal@example.com"}])

        self.assertEqual(result, [existing.id])
        # No duplicate contact created for the same email.
        matches = await Contact.filter(email="alice.gcal@example.com").all()
        self.assertEqual(len(matches), 1)

    async def test_new_contact_is_created(self):
        Contact = get_model("Contact")
        Meeting = get_model("Meeting")

        email = "bob.gcal@example.com"
        self.assertIsNone(await Contact.filter(email=email).first())

        result = await Meeting.resolve_attendees([{"name": "Bob", "email": email}])

        self.assertEqual(len(result), 1)
        created = await Contact.filter(id=result[0]).first()
        self.assertIsNotNone(created)
        self.assertEqual(created.name, "Bob")
        self.assertEqual(created.email, email)

    async def test_no_name_falls_back_to_email(self):
        Contact = get_model("Contact")
        Meeting = get_model("Meeting")

        email = "charlie.gcal@example.com"
        result = await Meeting.resolve_attendees([{"name": "No Name", "email": email}])

        created = await Contact.filter(id=result[0]).first()
        self.assertEqual(created.name, email)

    async def test_multiple_attendees_mixed(self):
        Contact = get_model("Contact")
        Meeting = get_model("Meeting")

        existing = await Contact.create(name="Dana", email="dana.gcal@example.com")

        result = await Meeting.resolve_attendees(
            [
                {"name": "Dana", "email": "dana.gcal@example.com"},
                {"name": "Eve", "email": "eve.gcal@example.com"},
            ]
        )

        self.assertEqual(len(result), 2)
        self.assertEqual(result[0], existing.id)
        eve = await Contact.filter(email="eve.gcal@example.com").first()
        self.assertEqual(result[1], eve.id)
