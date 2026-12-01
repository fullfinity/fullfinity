# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Merging tickets stops the merged tickets' running SLA clocks; the target keeps its own."""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestTicketMergeSla(TestCase):
    async def test_running_clocks_stop_settled_stay_target_untouched(self):
        team = (await get_model("HelpdeskTeam").create(name=f"SLA-{uuid.uuid4().hex[:6]}"))[0]
        SLA = get_model("HelpdeskSLA")
        await SLA.create(team=team, name="Respond", target_kind="First Response", time_hours=4)
        await SLA.create(team=team, name="Resolve", target_kind="Resolution", time_hours=24)
        Ticket = get_model("HelpdeskTicket")
        target = (await Ticket.create(name="Outage", team=team))[0]
        dup = (await Ticket.create(name="Outage again", team=team))[0]
        Status = get_model("HelpdeskSLAStatus")
        # The duplicate's first response was already met; its resolution clock is running.
        await dup._reach_first_response()

        await target.merge_tickets([dup])

        remaining = await Status.filter(ticket=dup.id).all()
        self.assertEqual([s.status for s in remaining], ["Reached"])
        self.assertEqual(len(await Status.filter(ticket=target.id, status="Ongoing").all()), 2)
