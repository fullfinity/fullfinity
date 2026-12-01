# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Helpdesk Phase 7 — CSAT ratings."""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class RatingBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()

    async def _contact(self, name):
        return (await get_model("Contact").create(name=name, email=f"{name}-{uuid.uuid4().hex[:6]}@x.com"))[0]

    async def _ticket(self, **vals):
        Team = get_model("HelpdeskTeam")
        Ticket = get_model("HelpdeskTicket")
        team = await Team.filter(name="Support").first() or (await Team.create(name="Support"))[0]
        vals.setdefault("name", "Rate me")
        vals.setdefault("team", team)
        return (await Ticket.create(**vals))[0]


class TestRating(RatingBase):
    async def test_submit_rating_records_score(self):
        Rating = get_model("HelpdeskRating")
        ticket = await self._ticket()
        r = await ticket.submit_rating(5, comment="Great support!")
        self.assertEqual(r.score, 5)
        self.assertEqual(r.comment, "Great support!")
        self.assertEqual(r.ticket_id, ticket.id)
        found = await Rating.filter(ticket=ticket).all()
        self.assertEqual(len(found), 1)

    async def test_rating_score_reflects_latest(self):
        Ticket = get_model("HelpdeskTicket")
        ticket = await self._ticket()
        await ticket.submit_rating(2)
        await ticket.submit_rating(4)
        fresh = await Ticket.filter(id=ticket.id).first()
        self.assertEqual(fresh.rating_score, 4)

    async def test_no_rating_means_zero(self):
        Ticket = get_model("HelpdeskTicket")
        ticket = await self._ticket()
        fresh = await Ticket.filter(id=ticket.id).first()
        self.assertEqual(fresh.rating_score, 0)

    async def test_score_out_of_range_rejected(self):
        ticket = await self._ticket()
        with self.assertRaises(UserError):
            await ticket.submit_rating(6)
        with self.assertRaises(UserError):
            await ticket.submit_rating(0)


class TestCsatMagicLink(RatingBase):
    async def test_rating_link_and_submit(self):
        customer = await self._contact("cust6")
        ticket = await self._ticket(contact=customer)

        link = await ticket._rating_link()
        self.assertIsNotNone(link)
        self.assertIn("/support/rate/", link)

        token = link.rsplit("/", 1)[-1]
        access = await get_model("PortalAccess").validate_token(token)
        self.assertIsNotNone(access)
        self.assertEqual(access.model, "HelpdeskTicket")
        self.assertEqual(access.record_id, ticket.id)

        rating = await ticket.submit_rating(score=5, comment="great", contact=customer)
        self.assertEqual(rating.score, 5)
        fresh = await get_model("HelpdeskTicket").filter(id=ticket.id).first()
        self.assertEqual(fresh.rating_score, 5)
