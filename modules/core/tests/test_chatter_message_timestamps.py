# SPDX-License-Identifier: Apache-2.0
"""
A chatter message must come back WITH the time it was posted.

The Messages panel dates every entry from `created_date`, and that stamp does NOT ride along
for free: an explicit field list adds only `id` and the display-name fields, so a field set
that forgets `created_date` serves messages with no date key at all — and the client, reading
an absent value as "now", dated every message in the panel "a few seconds ago" no matter how
old it was.

The messages are dropped from the identity map before the endpoint runs, because that is the
only honest reproduction: a record still cached from its own creation serializes every column
it was created with, so an in-request create + read hides a missing field entirely. A page load
reads rows it did not write.
"""

from datetime import datetime, timezone

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestChatterMessageTimestamps(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        admin = await cls.ensure_admin_user()
        await admin.fetch_related("contact")
        cls.author = admin.contact

    async def test_record_messages_carry_created_date(self):
        from fullfinity.modules.core.routes.activity_stream import (
            ActivityStreamController,
            RecordMessagesPayload,
        )

        Message = get_model("Message")
        Contact = get_model("Contact")
        doc = await Contact.create(name="Chatter Timestamp Doc")

        for body in ("first post", "second post"):
            await Message.create_message(
                body=body,
                subject="",
                author=self.author,
                message_type="Message",
                model="Contact",
                document=doc.id,
                contacts=[],
                attachments=[],
            )

        stored = {
            row["id"]: row["created_date"]
            for row in await Message.filter(model="Contact", document=doc.id)
            .values("id", "created_date")
            .all()
        }
        for message_id in stored:
            self.env.invalidate_cached("Message", message_id)

        ctrl = ActivityStreamController(request=None)
        result = await ctrl.get_record_messages(
            None, RecordMessagesPayload(model="Contact", document=doc.id)
        )
        rows = result["data"]
        # Both posts plus the "Record Created" tracking entry the record's creation logged.
        self.assertEqual(len(rows), 3, "expected the record's whole chatter back")

        for row in rows:
            self.assertIn(
                "created_date",
                row,
                "the chatter payload must carry created_date — without it the panel dates "
                "every message 'a few seconds ago'",
            )
            self.assertIsNotNone(row["created_date"], "created_date came back empty")
            served = datetime.fromisoformat(str(row["created_date"]).replace("Z", "+00:00"))
            expected = stored[row["id"]]
            if expected.tzinfo is None:
                expected = expected.replace(tzinfo=timezone.utc)
            self.assertEqual(
                served.replace(microsecond=0),
                expected.replace(microsecond=0),
                "the served stamp must be the message's own posting time",
            )
