# SPDX-License-Identifier: Apache-2.0
"""The Collaborate feed is one row per CONVERSATION, not one per message.

A live chat of thirty one-line messages was thirty rows, each opening the same ticket. A row
now stands for a record's thread or a chat channel: its latest message, how many messages it
holds in this feed, and how many are unread for the reader. An automatic email nobody wrote
(a chat transcript mailed to the visitor) is a record of what went out, not anyone's turn in
the conversation, and stays off the feed.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestConversationFeed(TestCase):
    async def test_the_feed_is_one_row_per_conversation(self):
        from fullfinity.modules.core.routes.activity_stream import ActivityStreamController, StreamQueryPayload

        User, Contact, Message, Notified = (
            get_model(n) for n in ("User", "Contact", "Message", "FkMessageNotifiedContact")
        )
        reader = (await User.create(name="feed reader", email=f"feed-{uuid.uuid4().hex[:6]}@x.com"))[0]
        await reader.fetch_related("contact")
        writer = (await Contact.create(name="Feed Writer"))[0]
        customer = (await Contact.create(name="Feed Customer"))[0]
        mine = [["link", [reader.contact.id]]]

        said = []
        for text in ("hello", "are you there?", "ok thanks"):
            said.append((await Message.create(
                model="Contact", document=customer.id, author=writer.id, message_type="Message",
                content=text, notified_contacts=mine,
            ))[0])
        await Message.create(
            model="Contact", document=customer.id, author=None, message_type="Message",
            direction="Outbound", content="Here is a copy of the conversation", notified_contacts=mine,
        )
        # Two of the three are already read.
        for msg in said[:2]:
            row = await Notified.filter(message=msg.id, contact=reader.contact.id).first()
            await row.update(read=True)

        self.act_as(reader)
        page = await ActivityStreamController(request=None).get_activity_stream(
            None, StreamQueryPayload(filter_type="mentions")
        )
        rows = [r for r in page["items"] if r.get("model") == "Contact" and r.get("document") == customer.id]
        self.assertEqual(len(rows), 1, "one conversation, one row")
        row = rows[0]
        self.assertEqual(row["type"], "conversation")
        self.assertEqual(row["count"], 3, "the transcript email nobody wrote is not part of it")
        self.assertEqual(row["unread"], 1)
        self.assertEqual(row["content"], "ok thanks")
        self.assertEqual(row["author"], "Feed Writer")

    async def test_a_note_with_no_author_and_no_direction_is_in_the_feed(self):
        """Excluding the system's outbound copies once excluded every author-less message
        with no `direction` as well: the negated condition is NULL, not true, for those."""
        from fullfinity.modules.core.routes.activity_stream import ActivityStreamController, StreamQueryPayload

        User, Contact, Message = (get_model(n) for n in ("User", "Contact", "Message"))
        reader = (await User.create(name="feed reader 2", email=f"feed-{uuid.uuid4().hex[:6]}@x.com"))[0]
        await reader.fetch_related("contact")
        record = (await Contact.create(name="Feed Record"))[0]
        await Message.create(
            model="Contact", document=record.id, author=None, message_type="Note",
            content="Reminder raised by a scheduled job", notified_contacts=[["link", [reader.contact.id]]],
        )
        self.act_as(reader)
        page = await ActivityStreamController(request=None).get_activity_stream(
            None, StreamQueryPayload(filter_type="mentions")
        )
        rows = [r for r in page["items"] if r.get("model") == "Contact" and r.get("document") == record.id]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "Reminder raised by a scheduled job")

    async def test_a_message_that_is_only_a_file_previews_as_the_file(self):
        """A live-chat visitor's upload is a message with no text and one file. Previewed from
        its text alone, the conversation's row read "Visitor:" followed by nothing; and the
        thread payload must carry what a chat draws the file with (its name and size)."""
        import base64
        from fullfinity.modules.core.routes.activity_stream import (
            ActivityStreamController, StreamQueryPayload, record_messages_payload,
        )

        User, Contact, Message, Attachment = (get_model(n) for n in ("User", "Contact", "Message", "Attachment"))
        reader = (await User.create(name="feed reader 3", email=f"feed-{uuid.uuid4().hex[:6]}@x.com"))[0]
        await reader.fetch_related("contact")
        visitor = (await Contact.create(name="File Visitor"))[0]
        record = (await Contact.create(name="File Record"))[0]
        data = b"col1,col2\n1,2\n"
        att_id = await Attachment.create_from_file(
            base64.b64encode(data).decode(), "product.category.xlsx", model="Contact", record=record.id
        )
        msg = (await Message.create(
            model="Contact", document=record.id, author=visitor.id, message_type="Message",
            content="", attachments=[["link", att_id]], notified_contacts=[["link", [reader.contact.id]]],
        ))[0]

        self.act_as(reader)
        page = await ActivityStreamController(request=None).get_activity_stream(
            None, StreamQueryPayload(filter_type="mentions")
        )
        rows = [r for r in page["items"] if r.get("model") == "Contact" and r.get("document") == record.id]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["content"], "product.category.xlsx")

        thread = await record_messages_payload("Contact", record.id)
        sent = next(m for m in thread["data"] if m["id"] == msg.id)
        self.assertEqual([a["name"] for a in sent["attachments"]], ["product.category.xlsx"])
        self.assertEqual(sent["attachments"][0]["file_size"], len(data))
