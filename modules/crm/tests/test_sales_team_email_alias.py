# SPDX-License-Identifier: Apache-2.0
"""A sales team's email alias: mail to it becomes a lead for the team.

Run: ./fullfinity-server -c config.yaml test --module crm -k test_sales_team_email_alias
"""
import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestSalesTeamEmailAlias(TestCase):
    async def test_mail_to_the_alias_becomes_a_lead_for_the_team(self):
        alias = f"sales-{uuid.uuid4().hex[:6]}"
        team = (await get_model("SalesTeam").create(name="Inbound", email_alias=alias))[0]
        route, lead = await get_model("EmailRoute").route_inbound(
            [f"{alias}@example.test"], "buyer@example.test", "Pricing for 40 users", "Body")
        self.assertIsNotNone(route)
        lead = await get_model("CrmLead").filter(id=lead.id).first()
        self.assertEqual((lead.name, lead.team_id), ("Pricing for 40 users", team.id))
