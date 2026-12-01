# SPDX-License-Identifier: Apache-2.0
"""
Messaging & Collaboration Tests

Tests for:
- Message creation (Message, Note, Tracking types)
- Follower management
- Mention parsing (@username)
- Field change tracking
- Channel creation
- Activity lifecycle (create, done, cancel)
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError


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

    async def test_linking_an_existing_attachment(self):
        """`["link", id]` links a file that already exists — how a generated document
        (a shipping label, a report) is filed onto the record it belongs to.

        This branch raised AttributeError for every caller until it had a test:
        `get()` is a QuerySet method, not a Model one.
        """
        import base64

        Attachment = get_model("Attachment")
        Contact = get_model("Contact")
        Message = get_model("Message")
        if not self.author:
            self.skipTest("admin contact (author) not found")

        contact = await Contact.create(name="Attachment Link Contact")
        attachment_id = await Attachment.create_from_file(
            base64.b64encode(b"a generated document"), "generated.pdf",
            model="Contact", record=contact.id,
        )

        msg = await Message.create_message(
            body="Document attached", subject="Document", author=self.author,
            message_type="Note", model="Contact", document=contact.id,
            contacts=[], attachments=[["link", attachment_id]],
        )

        self.assertIsNotNone(msg)
        message = await Message.filter(id=msg.id).prefetch_related("attachments").first()
        self.assertEqual([a.id for a in (message.attachments or [])], [attachment_id])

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
        from fullfinity.modules.core.models.collaborate import parse_mentions

        admin = await self.ensure_admin_user()
        await admin.fetch_related("contact")

        mentions = await parse_mentions("Hey @admin, check this out")
        self.assertIsInstance(mentions, list)
        # @admin must resolve to the admin user's contact (matched by name).
        self.assertIn(admin.contact.id, [c.id for c in mentions])


class TestFollowers(TestCase):
    """Followers are the record's navigable `followers` M2M(Contact), injected on every
    _collaborate model; `Message.record_followers` is the one resolver every caller uses."""

    async def test_add_follower(self):
        """Adding a contact to a record's `followers` makes it a follower."""
        Contact = get_model("Contact")
        Message = get_model("Message")

        doc = await Contact.create(name="Follower Doc Contact")
        follower_contact = await Contact.create(name="Follower Person")

        await doc.update(followers=[["link", follower_contact.id]])

        resolved = await Message.record_followers("Contact", doc.id)
        self.assertEqual({c.id for c in resolved}, {follower_contact.id})

    async def test_multiple_followers(self):
        """A record can have multiple followers, and re-linking is additive (the way
        _apply_auto_follow adds a new follower without dropping the prior one)."""
        Contact = get_model("Contact")
        Message = get_model("Message")

        doc = await Contact.create(name="Multi Follower Doc")
        f1 = await Contact.create(name="Follower One")
        f2 = await Contact.create(name="Follower Two")

        await doc.update(followers=[["link", [f1.id, f2.id]]])
        resolved = await Message.record_followers("Contact", doc.id)
        self.assertEqual({c.id for c in resolved}, {f1.id, f2.id})

        # A later single-link update is additive when the relation is loaded first —
        # exactly the contract _apply_auto_follow and the manage_followers route use.
        again = await Contact.filter(id=doc.id).first()
        await again.fetch_related("followers")
        f3 = await Contact.create(name="Follower Three")
        await again.update(followers=[["link", f3.id]])
        resolved = await Message.record_followers("Contact", doc.id)
        self.assertEqual({c.id for c in resolved}, {f1.id, f2.id, f3.id})


class TestNotificationReadTracking(MessagingTestBase):
    """Per-recipient read state for document messages — the FkMessageNotifiedContact.read junction
    is the notification inbox; the badge count and the popover list read from it."""

    async def _reader(self):
        import uuid

        User = get_model("User")
        em = f"reader-{uuid.uuid4().hex[:6]}@x.com"
        await User.create(name="Reader", email=em)
        reader = await User.filter(email=em).prefetch_related("contact").first()
        return reader, reader.contact

    async def test_read_roundtrip_and_count(self):
        from fullfinity.modules.core.routes.activity_stream import ActivityStreamController, MarkReadPayload

        Message = get_model("Message")
        Contact = get_model("Contact")
        Notified = get_model("FkMessageNotifiedContact")

        reader, rc = await self._reader()
        doc = await Contact.create(name="Followed Doc")
        await doc.update(followers=[["link", rc.id]])

        # Author posts with send=True → the follower (reader) gets a notified row, unread.
        await Message.create_message(
            body="hi reader", subject="", author=self.author,
            message_type="Message", model="Contact", document=doc.id,
            contacts=[], attachments=[], send=True,
        )
        self.assertEqual(await Notified.filter(contact=rc.id, read=False).count(), 1)

        # Badge count (the endpoint) sees the same unread.
        self.act_as(reader)
        ctrl = ActivityStreamController(request=None)
        before = await ctrl.get_unread_count(None)
        self.assertEqual(before["breakdown"]["messages"], 1)

        # Mark read by record (the Form-dwell scope) → unread clears.
        res = await ctrl.mark_read(None, MarkReadPayload(model="Contact", document=doc.id))
        self.assertEqual(res["updated"], 1)
        self.assertEqual(await Notified.filter(contact=rc.id, read=False).count(), 0)
        after = await ctrl.get_unread_count(None)
        self.assertEqual(after["breakdown"]["messages"], 0)

    async def test_mark_read_no_scope_is_noop(self):
        from fullfinity.modules.core.routes.activity_stream import ActivityStreamController, MarkReadPayload

        reader, rc = await self._reader()
        self.act_as(reader)
        res = await ActivityStreamController(request=None).mark_read(None, MarkReadPayload())
        self.assertEqual(res["updated"], 0)  # no message_id/model+document/all → never blanket-wipe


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

    async def test_activity_refuses_an_unsaved_placement(self):
        """An activity cannot be scheduled on a row that has no record behind it.

        The client mints a temporary id for a row the user is still filling in — an
        embedded board's new child, held on the parent form as a pending create — and it
        is always zero or negative. One of those reaching the server used to be written
        straight into `record`, producing an activity pointed at an id nothing will ever
        have: the row is saved under a real one, and the activity is left attached to
        nothing and visible nowhere.
        """
        Activity = get_model("Activity")
        ActivityType = get_model("ActivityType")

        admin = await self.ensure_admin_user()
        activity_type = await ActivityType.filter().first()
        if not activity_type:
            self.skipTest("no activity type fixture")

        base = {
            "name": "Scheduled too early",
            "activity_type": activity_type,
            "assigned_to": admin,
        }

        # A client temp id, and the absent halves of a placement.
        for placement in (
            {"model": "Contact", "record": -1},
            {"model": "Contact", "record": 0},
            {"model": "Contact", "record": None},
            {"model": None, "record": 5},
        ):
            try:
                await Activity.create([{**base, **placement}])
            except ValidationError:
                continue
            # Named, so a regression says WHICH shape got through.
            raise AssertionError(f"accepted an activity placed on {placement}")

        # And it cannot be MOVED onto one either.
        activity = await Activity.create([{**base, "model": "Contact", "record": 1}])
        with self.assertRaises(ValidationError):
            await activity.update(record=-2)
        # The half not being written still counts: clearing the model alone is as broken
        # as clearing the record.
        with self.assertRaises(ValidationError):
            await activity.update(model="")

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
            # Every activity is about a record — there is no surface that schedules one
            # without saying where it sits, and the create path now says so. This test only
            # ever cared about the deadline, so it states a placement and moves on.
            model="Contact",
            record=1,
        )
        self.assertIsNotNone(activity.deadline)
