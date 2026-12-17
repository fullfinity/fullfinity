# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Reading a record's thread — the parts that don't need the model to answer.

Everything here is the preparation: which messages are included, in what order, and what
they look like once the markup is gone. Getting this wrong is invisible in the output —
a summary built from a reversed or truncated thread still reads plausibly.

Run with:
    ./fullfinity-server -c config.yaml test --module ai -k thread
"""

from fullfinity.engine.base import AccessError, UserError, get_model
from fullfinity.engine.testing import TestCase

from fullfinity.engine.assistant.thread import _plain, _thread_text


class TestPlainText(TestCase):
    async def test_markup_is_stripped(self):
        self.assertEqual(_plain("<p>Hello <b>there</b></p>"), "Hello there")

    async def test_paragraphs_stay_separated(self):
        """Flattening a message to one line loses where each thought ended."""
        self.assertEqual(_plain("<p>One</p><p>Two</p>"), "One\nTwo")

    async def test_empty_body_is_empty(self):
        self.assertEqual(_plain(None), "")
        self.assertEqual(_plain("<p></p>"), "")


class TestThreadText(TestCase):
    async def setUp(self):
        Contact = get_model("Contact")
        Message = get_model("Message")
        self.author = (await Contact.create(name="Dana Reed"))[0]
        for body in ("First message", "Second message", "Third message"):
            await Message.create(
                model="Contact",
                document=self.author.id,
                content=f"<p>{body}</p>",
                author=self.author.id,
            )

    async def test_thread_reads_oldest_first(self):
        """The query takes the newest N, but a conversation only makes sense forwards."""
        text = await _thread_text("Contact", self.author.id)
        self.assertLess(text.index("First message"), text.index("Third message"))

    async def test_each_message_is_attributed(self):
        """"Who committed to what" is most of what a summary is for."""
        text = await _thread_text("Contact", self.author.id)
        self.assertIn("Dana Reed", text)

    async def test_a_thread_on_another_record_is_not_included(self):
        Contact = get_model("Contact")
        Message = get_model("Message")
        other = (await Contact.create(name="Someone Else"))[0]
        await Message.create(model="Contact", document=other.id, content="<p>Unrelated</p>")
        text = await _thread_text("Contact", self.author.id)
        self.assertNotIn("Unrelated", text)

    async def test_tracking_entries_are_not_part_of_the_conversation(self):
        """Field-change entries are the audit log, and a record has them from creation."""
        Message = get_model("Message")
        await Message.create(
            model="Contact",
            document=self.author.id,
            content="<p>Status changed</p>",
            message_type="Tracking",
        )
        text = await _thread_text("Contact", self.author.id)
        self.assertNotIn("Status changed", text)

    async def test_a_record_with_no_conversation_says_so_rather_than_asking_the_model(self):
        Contact = get_model("Contact")
        empty = (await Contact.create(name="No Thread"))[0]
        with self.assertRaises(UserError):
            await _thread_text("Contact", empty.id)


class TestThreadRespectsRecordAccess(TestCase):
    """A thread is read only through a record the caller can open.

    `Message`'s rule scopes record messages by MODEL; which ROWS of that model a person may read is
    decided by loading the record. Reading the thread straight from `Message` skipped that,
    so a person with any access to contacts could have another company's contact — internal
    notes included — summarised for them.
    """

    async def setUp(self):
        Company = get_model("Company")
        Contact = get_model("Contact")
        Message = get_model("Message")
        other_company = (await Company.create(name="Thread Access Elsewhere Ltd"))[0]
        self.hidden = (await Contact.create(name="Hidden Contact", company=other_company.id))[0]
        await Message.create(
            model="Contact", document=self.hidden.id, message_type="Note",
            content="<p>Internal: they are about to churn</p>",
        )
        self.visible = (await Contact.create(name="Visible Contact"))[0]
        await Message.create(
            model="Contact", document=self.visible.id, content="<p>Hello there</p>",
        )

    async def test_a_record_the_caller_cannot_open_has_no_thread_for_them(self):
        async with self.act_as_role("core_internal"):
            with self.assertRaises(AccessError):
                await _thread_text("Contact", self.hidden.id)

    async def test_a_record_the_caller_can_open_is_read(self):
        async with self.act_as_role("core_internal"):
            text = await _thread_text("Contact", self.visible.id)
        self.assertIn("Hello there", text)

    async def test_an_unknown_model_is_refused(self):
        with self.assertRaises(UserError):
            await _thread_text("NoSuchModelAnywhere", 1)
