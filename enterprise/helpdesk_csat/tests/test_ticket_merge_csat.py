# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Merging tickets moves their ratings onto the surviving ticket."""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestTicketMergeCsat(TestCase):
    async def test_ratings_move_to_the_target(self):
        Team = get_model("HelpdeskTeam")
        team = await Team.filter(name="Support").first() or (await Team.create(name="Support"))[0]
        Ticket = get_model("HelpdeskTicket")
        target = (await Ticket.create(name="Slow site", team=team))[0]
        dup = (await Ticket.create(name="Slow site (again)", team=team))[0]
        rating = await dup.submit_rating(4, comment="Quick answer")

        await target.merge_tickets([dup])

        rating = await get_model("HelpdeskRating").filter(id=rating.id).first()
        self.assertEqual(rating.ticket_id, target.id)
        target = await Ticket.filter(id=target.id).first()
        self.assertEqual(target.rating_score, 4)
