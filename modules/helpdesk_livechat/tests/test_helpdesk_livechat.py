"""Live chat — a website visitor conversation backed by a HelpdeskTicket.

Covers: session start (ticket + visitor contact + Chat channel), visitor/agent messages,
the visitor transcript view (is_agent flags, oldest-first), and the hard rule that an
internal Note never appears in the visitor transcript.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class LiveChatBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        Team = get_model("HelpdeskTeam")
        cls.team = await Team.filter(name="Support").first()
        if not cls.team:
            cls.team = (await Team.create(name="Support"))[0]

    async def _widget(self):
        return (await get_model("LiveChatChannel").create(
            name=f"Widget-{uuid.uuid4().hex[:6]}", team=self.team
        ))[0]

    async def _agent(self):
        contact = (await get_model("Contact").create(name="Agent Smith", email=f"a-{uuid.uuid4().hex[:6]}@x.com"))[0]
        user = (await get_model("User").create(name="Agent Smith", email=contact.email, contact=contact))[0]
        return user


class TestWidgetConfig(LiveChatBase):
    async def test_embed_code_carries_channel_and_db(self):
        # The widget's fetches are cookieless, so the embed snippet must carry the channel
        # AND the tenant DB (data-db) or cross-origin requests can't resolve a database.
        widget = await self._widget()
        code = widget.embed_code
        self.assertIn("/livechat/widget.js", code)
        self.assertIn(f'data-channel="{widget.id}"', code)
        self.assertIn("data-db=", code)


class TestLiveChatFlow(LiveChatBase):
    async def test_start_creates_chat_ticket_and_session(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Jordan", visitor_email="jordan@x.com")
        self.assertTrue(session.token)
        self.assertEqual(session.status, "Active")
        ticket = await get_model("HelpdeskTicket").filter(id=session.ticket_id).first()
        self.assertIsNotNone(ticket)
        self.assertEqual(ticket.channel, "Chat")
        await ticket.fetch_related("team", "contact")
        self.assertEqual(ticket.team_id, self.team.id)
        self.assertEqual(ticket.contact.email, "jordan@x.com")

    async def test_visitor_and_agent_messages_roundtrip(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Pat")
        agent = await self._agent()

        await session.post_visitor_message("hi, my order is late")
        await session.post_agent_reply("Sorry to hear that — checking now.", author=agent)
        await session.post_visitor_message("thanks!")

        transcript = await session.messages_for_visitor(after_id=0)
        self.assertEqual(len(transcript), 3)
        self.assertEqual(transcript[0]["body"], "hi, my order is late")
        self.assertFalse(transcript[0]["is_agent"])      # visitor
        self.assertTrue(transcript[1]["is_agent"])        # agent
        self.assertFalse(transcript[2]["is_agent"])       # visitor

        # cursor paging: nothing after the last id
        last_id = transcript[-1]["id"]
        self.assertEqual(await session.messages_for_visitor(after_id=last_id), [])

    async def test_internal_note_never_in_visitor_transcript(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Sam")
        agent = await self._agent()
        await session.post_visitor_message("question")
        await agent.fetch_related("contact")
        # An internal note on the backing ticket.
        await get_model("Message").create(
            content="INTERNAL: VIP customer",
            author=agent.contact,
            message_type="Note",
            model="HelpdeskTicket",
            document=session.ticket_id,
        )
        bodies = {m["body"] for m in await session.messages_for_visitor(after_id=0)}
        self.assertIn("question", bodies)
        self.assertNotIn("INTERNAL: VIP customer", bodies)


class TestIdentityResume(LiveChatBase):
    """Logged-in (known-identity) visitors resume by Contact, not by per-browser token."""

    async def _contact(self):
        return (await get_model("Contact").create(
            name="Logged In", email=f"li-{uuid.uuid4().hex[:6]}@x.com"
        ))[0]

    async def test_resume_for_contact_none_when_no_open_chat(self):
        widget = await self._widget()
        contact = await self._contact()
        self.assertIsNone(await get_model("LiveChatSession").resume_for_contact(widget, contact))

    async def test_resume_or_start_reuses_open_chat(self):
        widget = await self._widget()
        contact = await self._contact()
        Session = get_model("LiveChatSession")
        first = await Session.resume_or_start_for_contact(widget, contact)
        again = await Session.resume_or_start_for_contact(widget, contact)
        # Same session/ticket — no second ticket for the same identity on the same widget.
        self.assertEqual(first.id, again.id)
        self.assertEqual(first.ticket_id, again.ticket_id)
        tickets = await get_model("HelpdeskTicket").filter(contact=contact.id, channel="Chat").count()
        self.assertEqual(tickets, 1)

    async def test_closed_chat_starts_fresh(self):
        widget = await self._widget()
        contact = await self._contact()
        Session = get_model("LiveChatSession")
        first = await Session.resume_or_start_for_contact(widget, contact)
        await first.close()
        self.assertIsNone(await Session.resume_for_contact(widget, contact))
        second = await Session.resume_or_start_for_contact(widget, contact)
        self.assertNotEqual(first.id, second.id)  # a new ticket after the old one closed

    async def test_resume_is_scoped_per_widget(self):
        a, b = await self._widget(), await self._widget()
        contact = await self._contact()
        Session = get_model("LiveChatSession")
        on_a = await Session.resume_or_start_for_contact(a, contact)
        # The open chat on widget A must not be resumed for widget B.
        self.assertIsNone(await Session.resume_for_contact(b, contact))
        self.assertNotEqual(on_a.id, (await Session.resume_or_start_for_contact(b, contact)).id)


class TestAttachments(LiveChatBase):
    """Visitor uploads become Message attachments — shown in the agent chatter and the
    visitor transcript (cookieless signed URLs)."""

    async def test_visitor_attachment_threads_and_shows_in_transcript(self):
        import base64
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_name="Pat", visitor_email="pat@x.com")
        msg = await session.post_visitor_attachment("notes.txt", base64.b64encode(b"hello world").decode())
        # The attachment is linked to the message (M2M) -> the agent's chatter renders it.
        await msg.fetch_related("attachments")
        self.assertEqual(len(msg.attachments), 1)
        self.assertEqual(msg.attachments[0].name, "notes.txt")
        # The visitor transcript carries it with a cookieless, HMAC-signed view URL.
        att = (await session.messages_for_visitor(after_id=0))[-1]["attachments"]
        self.assertEqual(len(att), 1)
        self.assertEqual(att[0]["name"], "notes.txt")
        self.assertFalse(att[0]["is_image"])
        self.assertIn("/filestore/view/", att[0]["url"])
        self.assertIn("sig=", att[0]["url"])

    async def test_image_attachment_is_flagged(self):
        import base64
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_email="img@x.com")
        await session.post_visitor_attachment("pic.png", base64.b64encode(b"\x89PNG\r\n\x1a\n").decode())
        atts = [a for r in await session.messages_for_visitor(after_id=0) for a in r["attachments"]]
        self.assertEqual(len(atts), 1)
        self.assertTrue(atts[0]["is_image"])


class TestPresence(LiveChatBase):
    async def test_presence_roundtrip(self):
        widget = await self._widget()
        session = await get_model("LiveChatSession").start(widget, visitor_email="pres@x.com")
        self.assertFalse(await session.is_online())  # nothing touched yet
        await session.touch_seen()
        self.assertTrue(await session.is_online())   # seen key set → online
        self.assertFalse(await session.is_typing())
        await session.mark_typing()
        self.assertTrue(await session.is_typing())
