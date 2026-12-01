# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The ticket's SLA standing as one value — what the ribbon and the board read."""

import uuid
from datetime import datetime, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.utils import utc_now


class TestSlaState(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()

    async def _ticket(self):
        Team = get_model("HelpdeskTeam")
        team = await Team.filter(name="Support").first()
        if not team:
            team = (await Team.create(name="Support"))[0]
        return (await get_model("HelpdeskTicket").create(
            name=f"SLA-{uuid.uuid4().hex[:6]}", team=team
        ))[0]

    async def _policy(self, team_id):
        return (await get_model("HelpdeskSLA").create(
            name=f"P-{uuid.uuid4().hex[:5]}", team=team_id, time_hours=4
        ))[0]

    async def _clock(self, ticket, status, deadline=None):
        await ticket.fetch_related("team")
        return (await get_model("HelpdeskSLAStatus").create(
            ticket=ticket, sla=await self._policy(ticket.team_id),
            target_kind="First Response", status=status, deadline=deadline,
        ))[0]

    async def _reload(self, ticket):
        return await get_model("HelpdeskTicket").filter(id=ticket.id).first()

    async def test_no_clocks_is_not_the_same_as_meeting_one(self):
        # "No policy matched" and "every policy honoured" are different facts.
        ticket = await self._ticket()
        self.assertEqual((await self._reload(ticket)).sla_state, "No SLA")

    async def test_a_breach_outranks_everything_else(self):
        ticket = await self._ticket()
        await self._clock(ticket, "Reached")
        await self._clock(ticket, "Ongoing", utc_now() + timedelta(hours=3))
        await self._clock(ticket, "Breached")
        self.assertEqual((await self._reload(ticket)).sla_state, "Breached")

    async def test_still_running_outranks_already_met(self):
        # A ticket working against a live deadline is not "done" because an earlier target hit.
        ticket = await self._ticket()
        await self._clock(ticket, "Reached")
        await self._clock(ticket, "Ongoing", utc_now() + timedelta(hours=2))
        self.assertEqual((await self._reload(ticket)).sla_state, "Ongoing")

    async def test_the_deadline_shown_is_the_soonest_LIVE_one(self):
        ticket = await self._ticket()
        soon = utc_now() + timedelta(hours=1)
        await self._clock(ticket, "Ongoing", utc_now() + timedelta(hours=6))
        await self._clock(ticket, "Ongoing", soon)
        # A settled clock's deadline is not something to work toward, however early it is.
        await self._clock(ticket, "Breached", utc_now() - timedelta(hours=9))
        fresh = await self._reload(ticket)
        self.assertIsNotNone(fresh.sla_deadline)
        self.assertEqual(
            fresh.sla_deadline.replace(microsecond=0), soon.replace(microsecond=0)
        )

    async def test_a_settled_ticket_has_no_deadline_left(self):
        ticket = await self._ticket()
        await self._clock(ticket, "Reached", utc_now() - timedelta(hours=2))
        fresh = await self._reload(ticket)
        self.assertEqual(fresh.sla_state, "Reached")
        self.assertIsNone(fresh.sla_deadline)
