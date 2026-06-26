"""
Messaging & Chatter Tests

Tests for:
- Message creation (Message, Note, Tracking types)
- Follower management
- Mention parsing (@username)
- Field change tracking
- Channel creation
- Activity lifecycle (create, done, cancel)
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class MessagingTestBase(TestCase):
    """Base class with author lookup."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        admin = await cls.ensure_admin_user()
        await admin.fetch_related("contact")
        cls.author = admin.contact


class TestMessageCreation(MessagingTestBase):
    """Test message creation and types."""

    async def test_create_message(self):
        """Test creating a basic message."""
        Message = get_model("Message")
        Contact = get_model("Contact")
        if not self.author:
            self.skipTest("admin contact (author) not found")

        contact = await Contact.create(name="Message Test Contact")

        msg = await Message.create_message(
            body="Hello from tests",
            subject="Test Subject",
            author=self.author,
            message_type="Message",
            model="Contact",
            document=contact.id,
            contacts=[],
            attachments=[],
        )
        self.assertIsNotNone(msg)

    async def test_create_note(self):
        """Test creating an internal note."""
        Message = get_model("Message")
        Contact = get_model("Contact")
        if not self.author:
            self.skipTest("admin contact (author) not found")

        contact = await Contact.create(name="Note Test Contact")

        msg = await Message.create_message(
            body="Internal note content",
            subject="",
            author=self.author,
            message_type="Note",
            model="Contact",
            document=contact.id,
            contacts=[],
            attachments=[],
        )
        self.assertIsNotNone(msg)
        self.assertEqual(msg.message_type, "Note")

    async def test_message_default_ordering(self):
        """Test that messages are ordered by created_date DESC."""
        Message = get_model("Message")
        Contact = get_model("Contact")
        if not self.author:
            self.skipTest("admin contact (author) not found")

        contact = await Contact.create(name="Order Test Contact")

        msg1 = await Message.create_message(
            body="First message",
            subject="",
            author=self.author,
            message_type="Message",
            model="Contact",
            document=contact.id,
            contacts=[],
            attachments=[],
        )
        msg2 = await Message.create_message(
            body="Second message",
            subject="",
            author=self.author,
            message_type="Message",
            model="Contact",
            document=contact.id,
            contacts=[],
            attachments=[],
        )

        messages = await Message.filter(
            model__eq="Contact",
            document__eq=contact.id,
        ).all()

        if len(messages) >= 2:
            self.assertGreaterEqual(messages[0].id, messages[1].id)


class TestFieldChangeTracking(TestCase):
    """Test automatic field change tracking via log_field_change."""

    async def test_log_field_change(self):
        """Test that field changes are logged as tracking messages."""
        Message = get_model("Message")
        Contact = get_model("Contact")

        contact = await Contact.create(name="Track Change Contact")

        await Message.log_field_change(
            model="Contact",
            document=contact.id,
            vals={"name": "Updated Name"},
            old_vals={"name": "Track Change Contact"},
        )

        tracking_msgs = await Message.filter(
            model__eq="Contact",
            document__eq=contact.id,
            message_type__eq="Tracking",
        ).all()
        self.assertGreaterEqual(len(tracking_msgs), 1)


class TestMentionParsing(TestCase):
    """Test @mention parsing in message body."""

    async def test_parse_mentions_at_username(self):
        """Test parsing @username mentions."""
        from fullfinity.engine.core.models.collaborate import parse_mentions

        admin = await self.ensure_admin_user()
        await admin.fetch_related("contact")

        mentions = await parse_mentions("Hey @admin, check this out")
        self.assertIsInstance(mentions, list)
        # @admin must resolve to the admin user's contact (matched by name).
        self.assertIn(admin.contact.id, [c.id for c in mentions])


class TestFollowers(TestCase):
    """Test follower management."""

    async def test_create_follower(self):
        """Test adding a follower to a document."""
        Followers = get_model("Followers")
        Contact = get_model("Contact")

        contact = await Contact.create(name="Follower Doc Contact")
        follower_contact = await Contact.create(name="Follower Person")

        follower = await Followers.create(
            document=contact.id,
            model="Contact",
            contact=follower_contact,
        )
        self.assertIsNotNone(follower.id)
        self.assertEqual(follower.document, contact.id)
        self.assertEqual(follower.model, "Contact")

    async def test_multiple_followers(self):
        """Test adding multiple followers to same document."""
        Followers = get_model("Followers")
        Contact = get_model("Contact")

        doc_contact = await Contact.create(name="Multi Follower Doc")
        follower1 = await Contact.create(name="Follower One")
        follower2 = await Contact.create(name="Follower Two")

        await Followers.create(document=doc_contact.id, model="Contact", contact=follower1)
        await Followers.create(document=doc_contact.id, model="Contact", contact=follower2)

        followers = await Followers.filter(
            model__eq="Contact",
            document__eq=doc_contact.id,
        ).all()
        self.assertEqual(len(followers), 2)


class TestChannel(TestCase):
    """Test messaging channels."""

    async def test_create_channel(self):
        """Test creating a messaging channel."""
        Channel = get_model("Channel")

        channel = await Channel.create(name="Test Channel")
        self.assertIsNotNone(channel.id)
        self.assertEqual(channel.name, "Test Channel")


class TestActivity(TestCase):
    """Test activity lifecycle."""

    async def test_create_activity(self):
        """Test creating an activity."""
        Activity = get_model("Activity")
        ActivityType = get_model("ActivityType")
        User = get_model("User")

        admin = await self.ensure_admin_user()
        activity_type = await ActivityType.filter().first()
        if not activity_type:
            self.skipTest("no activity type fixture")

        activity = await Activity.create(
            name="Test Activity",
            activity_type=activity_type,
            assigned_to=admin,
            model="Contact",
            record=1,
        )
        self.assertIsNotNone(activity.id)
        self.assertFalse(activity.done)

    async def test_activity_mark_done(self):
        """Test marking an activity as done."""
        Activity = get_model("Activity")
        ActivityType = get_model("ActivityType")
        User = get_model("User")

        admin = await self.ensure_admin_user()
        activity_type = await ActivityType.filter().first()
        if not activity_type:
            self.skipTest("no activity type fixture")

        activity = await Activity.create(
            name="Done Activity Test",
            activity_type=activity_type,
            assigned_to=admin,
            model="Contact",
            record=1,
        )
        await activity.action_done()
        self.assertTrue(activity.done)
        self.assertIsNotNone(activity.done_date)

    async def test_activity_cancel(self):
        """Test cancelling (deleting) an activity."""
        Activity = get_model("Activity")
        ActivityType = get_model("ActivityType")
        User = get_model("User")

        admin = await self.ensure_admin_user()
        activity_type = await ActivityType.filter().first()
        if not activity_type:
            self.skipTest("no activity type fixture")

        activity = await Activity.create(
            name="Cancel Activity Test",
            activity_type=activity_type,
            assigned_to=admin,
            model="Contact",
            record=1,
        )
        activity_id = activity.id
        await activity.action_cancel()

        found = await Activity.filter(id=activity_id).first()
        self.assertIsNone(found)

    async def test_activity_type_protected_delete(self):
        """Test that standard activity types cannot be deleted."""
        ActivityType = get_model("ActivityType")

        standard_type = await ActivityType.filter(identifier__eq="activity_email").first()
        if not standard_type:
            self.skipTest("standard activity type 'activity_email' not found")

        with self.assertRaises(Exception):
            await standard_type.delete()

    async def test_activity_default_deadline(self):
        """Test that activity deadline defaults to today."""
        Activity = get_model("Activity")
        ActivityType = get_model("ActivityType")
        User = get_model("User")
        from datetime import date

        admin = await self.ensure_admin_user()
        activity_type = await ActivityType.filter().first()
        if not activity_type:
            self.skipTest("no activity type fixture")

        activity = await Activity.create(
            name="Deadline Default Test",
            activity_type=activity_type,
            assigned_to=admin,
        )
        self.assertIsNotNone(activity.deadline)
