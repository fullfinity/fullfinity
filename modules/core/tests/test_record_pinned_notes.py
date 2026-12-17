# SPDX-License-Identifier: Apache-2.0
"""
Pinning keeps an internal note at the top of a record's Messages panel.

Two halves, and the second is the one that is easy to get wrong:

* **Only a Note may be pinned.** A Message went out to the customer and a Tracking row is
  an audit entry nobody authored — neither is something a colleague *decides* is worth
  keeping in front of the next reader. The screen only draws the pin control on a note; if
  the rule lived only there, any other caller could pin an email to the top.
* **The ORDER is the server's.** The panel is paginated ten at a time, so a note pinned
  last quarter is "at the top" only if the endpoint sorts it onto page 1 — reordering the
  loaded page on the client can never reach a row it never asked for.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestChatterPinnedNotes(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        admin = await cls.ensure_admin_user()
        await admin.fetch_related("contact")
        cls.author = admin.contact

    async def _post(self, document, body, message_type):
        Message = get_model("Message")
        await Message.create_message(
            body=body,
            subject="",
            author=self.author,
            message_type=message_type,
            model="Contact",
            document=document,
            contacts=[],
            attachments=[],
        )
        return await Message.filter(model="Contact", document=document, content=body).first()

    async def test_only_notes_can_be_pinned(self):
        Contact = get_model("Contact")
        doc = await Contact.create(name="Pin Rule Doc")

        note = await self._post(doc.id, "quarterly billing, never monthly", "Note")
        self.assertTrue(await note.set_pinned(True))
        self.assertTrue(note.pinned)

        message = await self._post(doc.id, "your invoice is attached", "Message")
        with self.assertRaises(UserError):
            await message.set_pinned(True)
        self.assertFalse(message.pinned)

        tracking = await (
            get_model("Message")
            .filter(model="Contact", document=doc.id, message_type="Tracking")
            .first()
        )
        with self.assertRaises(UserError):
            await tracking.set_pinned(True)

        # Unpinning is the same call, and it round-trips.
        self.assertFalse(await note.set_pinned(False))
        self.assertFalse(note.pinned)

    async def test_pinned_note_leads_the_panel_from_any_page(self):
        from fullfinity.modules.core.routes.activity_stream import (
            ActivityStreamController,
            RecordMessagesPayload,
        )

        Contact = get_model("Contact")
        doc = await Contact.create(name="Pin Order Doc")

        # The note to pin goes in FIRST, so newest-first ordering buries it — the whole
        # point of the pin, and of asking for a single-row page below.
        note = await self._post(doc.id, "call the site manager before dispatch", "Note")
        for i in range(4):
            await self._post(doc.id, f"later message {i}", "Message")

        await note.set_pinned(True)

        ctrl = ActivityStreamController(request=None)
        result = await ctrl.get_record_messages(
            None, RecordMessagesPayload(model="Contact", document=doc.id, page=1, limit=1)
        )
        rows = result["data"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(
            rows[0]["id"],
            note.id,
            "a pinned note must sort onto the first page — the panel cannot reorder a row "
            "it was never served",
        )
        self.assertTrue(rows[0]["pinned"], "the panel needs the flag to draw the pin")

        # Unpinned, it falls back to its own place in the thread: oldest of six, so the
        # first page is somebody else's message again.
        await note.set_pinned(False)
        result = await ctrl.get_record_messages(
            None, RecordMessagesPayload(model="Contact", document=doc.id, page=1, limit=1)
        )
        self.assertNotEqual(result["data"][0]["id"], note.id)
        self.assertFalse(result["data"][0]["pinned"])
