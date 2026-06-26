"""
Email Route (inbound mail → record) tests.

Covers EmailRoute.route_inbound: an inbound email addressed to a configured
local-part creates a record in the target model and logs the email as that
record's first chatter message. Reply-threading onto existing records is
handled separately (by tracking id) and is not exercised here.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestEmailRoute(TestCase):
    async def test_route_creates_record_and_logs_message(self):
        """A matching route creates the target record and logs the email."""
        EmailRoute = get_model("EmailRoute")
        Message = get_model("Message")

        await EmailRoute.create(
            address="leads",
            target_model="Contact",
            target_name_field="name",
            active=True,
        )

        route, record = await EmailRoute.route_inbound(
            recipients=["leads@example.com", "someone-else@example.com"],
            sender_email="prospect@acme.com",
            subject="New enquiry",
            body="We would like a quote.",
        )

        self.assertIsNotNone(route)
        self.assertIsNotNone(record)
        self.assertEqual(record.name, "New enquiry")

        # The inbound email is logged as a chatter message on the new record.
        messages = await Message.filter(model="Contact", document=record.id).all()
        self.assertTrue(
            any(m.content == "We would like a quote." for m in messages),
            "inbound email body should be logged as a chatter message",
        )

    async def test_no_matching_route_returns_none(self):
        """No active route for any recipient → nothing created."""
        EmailRoute = get_model("EmailRoute")
        route, record = await EmailRoute.route_inbound(
            recipients=["nobody@example.com"],
            sender_email="x@y.com",
            subject="Hi",
            body="",
        )
        self.assertIsNone(route)
        self.assertIsNone(record)

    async def test_inactive_route_not_matched(self):
        """An inactive route is ignored."""
        EmailRoute = get_model("EmailRoute")
        await EmailRoute.create(
            address="archive",
            target_model="Contact",
            active=False,
        )
        route, record = await EmailRoute.route_inbound(
            recipients=["archive@example.com"],
            sender_email="x@y.com",
            subject="Hi",
            body="",
        )
        self.assertIsNone(route)
        self.assertIsNone(record)

    async def test_subject_defaults_when_missing(self):
        """A blank subject falls back to a placeholder so the record has a name."""
        EmailRoute = get_model("EmailRoute")
        await EmailRoute.create(
            address="support",
            target_model="Contact",
            target_name_field="name",
            active=True,
        )
        route, record = await EmailRoute.route_inbound(
            recipients=["support@example.com"],
            sender_email="x@y.com",
            subject="",
            body="help me",
        )
        self.assertIsNotNone(record)
        self.assertEqual(record.name, "(no subject)")

    async def test_unknown_target_model_rejected(self):
        """Creating a route to a non-existent model is rejected by validation."""
        from fullfinity.engine.base import ValidationError

        EmailRoute = get_model("EmailRoute")
        with self.assertRaises(ValidationError):
            await EmailRoute.create(
                address="bogus",
                target_model="NoSuchModel",
                active=True,
            )
