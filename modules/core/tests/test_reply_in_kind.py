# SPDX-License-Identifier: Apache-2.0
"""A reply is written in KIND with what it answers — decided by the server, not the screen.

The Collaborate feed lets a reader answer a record's conversation without the record's form
in front of them. There, "note or message?" is exactly the question people get wrong: a
teammate @mentions you in an internal note on a customer's order, you reply, and the reply
goes to the customer. So `Message.reply` makes the reply the same kind as what it answers:

* a reply to a NOTE is a note — the note's author is notified, the customer never is;
* a reply to the customer's MESSAGE is a message — the customer receives it.
"""

import json
import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestReplyInKind(TestCase):
    async def _setup(self):
        User, Contact = get_model("User"), get_model("Contact")
        me = (await User.create(name="Reply Me", email=f"me-{uuid.uuid4().hex[:6]}@x.com"))[0]
        mate = (await User.create(name="Reply Mate", email=f"mate-{uuid.uuid4().hex[:6]}@x.com"))[0]
        await me.fetch_related("contact")
        await mate.fetch_related("contact")
        customer = (await Contact.create(name="Reply Customer", email=f"cust-{uuid.uuid4().hex[:6]}@x.com"))[0]
        # The customer follows their own record, as a record's external party does.
        await customer.update(followers=[["link", [customer.id, me.contact.id, mate.contact.id]]])
        return me, mate, customer

    async def test_a_reply_to_a_teammates_note_stays_a_note(self):
        Message = get_model("Message")
        me, mate, customer = await self._setup()
        note = await Message.create_message(
            body="<p>can you check this one?</p>", subject="", author=mate.contact,
            message_type="Note", model="Contact", document=customer.id, contacts=[], attachments=[],
        )
        reply = await note.reply("<p>on it</p>", me.contact)
        reply = await Message.filter(id=reply.id).prefetch_related("notified_contacts").first()

        self.assertEqual(reply.message_type, "Note")
        notified = {c.id for c in reply.notified_contacts}
        self.assertIn(mate.contact.id, notified, "the note's author learns of the answer")
        self.assertNotIn(customer.id, notified)
        emailed = await Message.filter(model="Contact", document=customer.id, direction="Outbound").all()
        self.assertFalse(
            any(customer.email in (m.recipients or "") for m in emailed),
            "nothing about an internal note may be emailed to the customer",
        )

    async def test_a_reply_to_the_customers_message_reaches_the_customer(self):
        Message = get_model("Message")
        me, mate, customer = await self._setup()
        incoming = await Message.create(
            model="Contact", document=customer.id, author=customer.id, message_type="Message",
            direction="Inbound", content="<p>where is my order?</p>",
        )
        reply = await incoming[0].reply("<p>shipping today</p>", me.contact)
        reply = await Message.filter(id=reply.id).first()

        self.assertEqual(reply.message_type, "Message")
        self.assertIn(customer.email, json.loads(reply.recipients or "[]"))
