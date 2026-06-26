"""Helpdesk Phase 6 — customer portal: the trust-critical Note-vs-Message gate and automatic
reopen on a customer reply within the window. (CSAT lives in the helpdesk_csat add-on.)

The Note leak is the single most damaging bug in a helpdesk (an internal note reaching the
customer), so it is tested adversarially against the portal render path.
"""

import uuid
from datetime import datetime, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class HelpdeskPortalBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()
        Team = get_model("HelpdeskTeam")
        cls.team = await Team.filter(name="Support").first()
        if not cls.team:
            cls.team = (await Team.create(name="Support"))[0]

    async def _contact(self, name):
        return (await get_model("Contact").create(name=name, email=f"{name}-{uuid.uuid4().hex[:6]}@x.com"))[0]

    async def _ticket(self, contact, **vals):
        vals.setdefault("name", "Portal ticket")
        vals.setdefault("team", self.team)
        vals["contact"] = contact
        return (await get_model("HelpdeskTicket").create(**vals))[0]

    async def _reload(self, ticket):
        return await get_model("HelpdeskTicket").filter(id=ticket.id).first()

    async def _msg(self, ticket, author, message_type="Message", content="hi"):
        return (await get_model("Message").create(
            content=content,
            author=author,
            message_type=message_type,
            model="HelpdeskTicket",
            document=ticket.id,
        ))[0]


class TestNoteVisibilityGate(HelpdeskPortalBase):
    """Internal Notes must NEVER reach a portal user — render path is hard-gated to
    message_type='Message'."""

    async def test_portal_user_never_sees_notes(self):
        from fullfinity.modules.portal.routes.portal import PortalController

        customer = await self._contact("cust")
        agent_contact = await self._contact("agent")
        ticket = await self._ticket(customer)

        # Customer's own public message, an agent public reply, and an internal note.
        await self._msg(ticket, customer, "Message", "customer question")
        await self._msg(ticket, agent_contact, "Note", "INTERNAL: customer is on free plan")
        # An agent public reply addressed to the customer (recipient = customer).
        public_reply = await self._msg(ticket, agent_contact, "Message", "agent public reply")
        await public_reply.update(contacts=[["L", customer.id]])

        ctrl = PortalController(request=None)
        msgs = await ctrl._get_document_messages("HelpdeskTicket", ticket.id, True, customer)

        types = {m.message_type for m in msgs}
        self.assertNotIn("Note", types, "internal Note leaked to portal user")
        self.assertNotIn("Tracking", types)
        contents = {m.content for m in msgs}
        self.assertIn("customer question", contents)
        self.assertNotIn("INTERNAL: customer is on free plan", contents)

    async def test_internal_user_sees_everything(self):
        from fullfinity.modules.portal.routes.portal import PortalController

        customer = await self._contact("cust2")
        agent_contact = await self._contact("agent2")
        ticket = await self._ticket(customer)
        await self._msg(ticket, customer, "Message", "q")
        await self._msg(ticket, agent_contact, "Note", "note")

        ctrl = PortalController(request=None)
        msgs = await ctrl._get_document_messages("HelpdeskTicket", ticket.id, False, None)
        self.assertIn("Note", {m.message_type for m in msgs})


class TestReopenOnCustomerReply(HelpdeskPortalBase):
    async def test_customer_reply_within_window_reopens(self):
        customer = await self._contact("cust3")
        ticket = await self._ticket(customer)
        await ticket.action_close()
        ticket = await self._reload(ticket)
        await ticket.fetch_related("stage")
        self.assertTrue(ticket.stage.is_close)

        # A customer public reply lands on the ticket → auto-reopen (closed just now).
        await self._msg(ticket, customer, "Message", "actually, still broken")
        ticket = await self._reload(ticket)
        await ticket.fetch_related("stage")
        self.assertFalse(ticket.stage.is_close, "ticket should reopen on a customer reply in-window")

    async def test_customer_reply_after_window_stays_closed(self):
        customer = await self._contact("cust4")
        ticket = await self._ticket(customer)
        await ticket.action_close()
        # Push the close back beyond the default 7-day window.
        await ticket.update(closed_at=datetime.now() - timedelta(days=30))

        await self._msg(ticket, customer, "Message", "late reply")
        ticket = await self._reload(ticket)
        await ticket.fetch_related("stage")
        self.assertTrue(ticket.stage.is_close, "out-of-window reply must not reopen")

    async def test_agent_reply_does_not_reopen(self):
        customer = await self._contact("cust5")
        agent_contact = await self._contact("agent5")
        ticket = await self._ticket(customer)
        await ticket.action_close()

        await self._msg(ticket, agent_contact, "Message", "internal followup as message")
        ticket = await self._reload(ticket)
        await ticket.fetch_related("stage")
        self.assertTrue(ticket.stage.is_close, "an agent reply must not reopen a closed ticket")


