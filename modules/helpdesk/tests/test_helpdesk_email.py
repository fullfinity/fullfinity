# SPDX-License-Identifier: Apache-2.0
"""
Helpdesk Phase 2 — email intake & outbound.

Covers: per-team alias → EmailRoute sync, inbound routing creating a ticket
(via EmailRoute.route_inbound), agent reply threading + queued outbound email,
auto-acknowledge on email tickets, and the inbound loop guard.
"""

import email as email_lib
import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.modules.core.models.mail import is_auto_reply_email


class HelpdeskEmailBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()

    async def _team(self, **vals):
        Team = get_model("HelpdeskTeam")
        vals.setdefault("name", f"T-{uuid.uuid4().hex[:6]}")
        return (await Team.create(**vals))[0]


class TestEmailAliasRoute(HelpdeskEmailBase):
    async def test_alias_creates_route(self):
        EmailRoute = get_model("EmailRoute")
        alias = f"support{uuid.uuid4().hex[:5]}"
        team = await self._team(email_alias=alias)
        route = await EmailRoute.filter(address=alias).first()
        self.assertIsNotNone(route)
        await route.fetch_related("target_model")
        self.assertEqual(route.target_model.name, "HelpdeskTicket")
        self.assertTrue(route.active)
        self.assertEqual((route.defaults or {}).get("team"), team.id)
        await team.fetch_related("email_route")
        self.assertEqual(team.email_route.id, route.id)

    async def test_clearing_alias_deactivates_route(self):
        EmailRoute = get_model("EmailRoute")
        alias = f"sup{uuid.uuid4().hex[:5]}"
        team = await self._team(email_alias=alias)
        await team.update(email_alias="")
        # Deactivated routes are archived, so query for the inactive row explicitly.
        route = await EmailRoute.filter(address=alias, active=False).first()
        self.assertIsNotNone(route)
        self.assertFalse(route.active)


class TestInboundRouting(HelpdeskEmailBase):
    async def test_inbound_email_creates_ticket(self):
        EmailRoute = get_model("EmailRoute")
        Ticket = get_model("HelpdeskTicket")
        alias = f"help{uuid.uuid4().hex[:5]}"
        team = await self._team(email_alias=alias)

        route, record = await EmailRoute.route_inbound(
            recipients=[f"{alias}@example.com"],
            sender_email="customer@example.com",
            subject="My printer is broken",
            body="It won't turn on.",
        )
        self.assertIsNotNone(record)
        ticket = await Ticket.filter(id=record.id).first()
        self.assertEqual(ticket.name, "My printer is broken")
        self.assertEqual(ticket.email, "customer@example.com")
        await ticket.fetch_related("team")
        self.assertEqual(ticket.team.id, team.id)

        Message = get_model("Message")
        inbound = await Message.filter(model="HelpdeskTicket", document=ticket.id).all()
        self.assertTrue(any(m.from_email == "customer@example.com" for m in inbound))


    async def test_an_alias_written_as_a_full_address_takes_only_that_address(self):
        """What tells two companies' teams apart when they share one mailbox."""
        EmailRoute = get_model("EmailRoute")
        local = f"help{uuid.uuid4().hex[:5]}"
        team = await self._team(email_alias=f"{local}@acme.example")
        route, record = await EmailRoute.route_inbound(
            recipients=[f"{local}@acme.example"], sender_email="customer@example.com",
            subject="Login fails", body="Since this morning.")
        self.assertIsNotNone(record)
        ticket = await get_model("HelpdeskTicket").filter(id=record.id).first()
        self.assertEqual(ticket.team_id, team.id)
        route, record = await EmailRoute.route_inbound(
            recipients=[f"{local}@other.example"], sender_email="customer@example.com",
            subject="Login fails", body="Since this morning.")
        self.assertIsNone(record)

class TestOutbound(HelpdeskEmailBase):
    async def _email_ticket(self, alias_team=None):
        Ticket = get_model("HelpdeskTicket")
        team = alias_team or await self._team()
        return (
            await Ticket.create(
                name="Outbound test",
                team=team,
                email="cust@example.com",
                channel="Phone",  # avoid auto-ack here
            )
        )[0]

    async def test_post_reply_threads_and_queues(self):
        EmailMessage = get_model("EmailMessage")
        ticket = await self._email_ticket()
        msg = await ticket.post_reply("Here is how to fix it.", author=self.admin)
        self.assertIsNotNone(msg)
        self.assertEqual(msg.model, "HelpdeskTicket")
        self.assertEqual(msg.document, ticket.id)
        self.assertIsNotNone(msg.tracking_identifier)

        queued = await EmailMessage.filter(
            model="HelpdeskTicket", document=ticket.id, direction="Outbound", send_state="Queued"
        ).all()
        self.assertTrue(queued)
        self.assertIn("cust@example.com", queued[0].recipients)

    async def test_no_address_no_email(self):
        Ticket = get_model("HelpdeskTicket")
        ticket = (await Ticket.create(name="No email", team=await self._team(), channel="Phone"))[0]
        self.assertIsNone(await ticket.post_reply("hello"))


class TestAutoAcknowledge(HelpdeskEmailBase):
    async def test_email_ticket_is_acknowledged(self):
        Ticket = get_model("HelpdeskTicket")
        EmailMessage = get_model("EmailMessage")
        ticket = (
            await Ticket.create(
                name="Ack me", team=await self._team(), email="cust@example.com", channel="Email"
            )
        )[0]
        acks = await EmailMessage.filter(
            model="HelpdeskTicket", document=ticket.id, direction="Outbound", send_state="Queued"
        ).all()
        self.assertTrue(acks, "an email-channel ticket should get an auto-acknowledgement")

    async def test_phone_ticket_not_acknowledged(self):
        Ticket = get_model("HelpdeskTicket")
        EmailMessage = get_model("EmailMessage")
        ticket = (
            await Ticket.create(
                name="No ack", team=await self._team(), email="cust@example.com", channel="Phone"
            )
        )[0]
        acks = await EmailMessage.filter(
            model="HelpdeskTicket", document=ticket.id, direction="Outbound", send_state="Queued"
        ).all()
        self.assertEqual(acks, [])


class TestLoopGuard(HelpdeskEmailBase):
    def _msg(self, headers):
        raw = "".join(f"{k}: {v}\n" for k, v in headers.items()) + "\nbody"
        return email_lib.message_from_string(raw)

    async def test_auto_submitted_is_skipped(self):
        self.assertTrue(is_auto_reply_email(self._msg({"Auto-Submitted": "auto-replied", "From": "x@y.com"})))

    async def test_precedence_bulk_is_skipped(self):
        self.assertTrue(is_auto_reply_email(self._msg({"Precedence": "bulk", "From": "x@y.com"})))

    async def test_bounce_is_skipped(self):
        self.assertTrue(is_auto_reply_email(self._msg({"From": "MAILER-DAEMON@mail.example.com"})))

    async def test_normal_email_is_not_skipped(self):
        self.assertFalse(is_auto_reply_email(self._msg({"From": "customer@example.com", "Subject": "Help"})))
