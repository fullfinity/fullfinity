# SPDX-License-Identifier: Apache-2.0
"""Team scoping for canned responses.

Core decides "mine or shared"; helpdesk narrows that to "and for a team I'm in". The rule that
matters is the one an agent notices when it's wrong: a response targeted at a team you don't
belong to must not appear in your composer.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestCannedResponseTeamScope(TestCase):
    async def setUp(self):
        self.CannedResponse = get_model("CannedResponse")
        self.user = await self.ensure_admin_user()
        self.act_as(self.user)

        Team = get_model("HelpdeskTeam")
        self.my_team = (await Team.create(name="Billing", members=[["link", [self.user.id]]]))[0]
        self.other_team = (await Team.create(name="Technical"))[0]

    async def _shortcuts(self):
        return [r["shortcut"] for r in await self.CannedResponse.composer_options()]

    async def test_untargeted_response_is_offered_to_everyone(self):
        await self.CannedResponse.create(shortcut="hello", body="<p>Hi.</p>")
        self.assertIn("hello", await self._shortcuts())

    async def test_own_team_response_is_offered(self):
        await self.CannedResponse.create(shortcut="invoice", body="<p>Your invoice…</p>", team=self.my_team.id)
        self.assertIn("invoice", await self._shortcuts())

    async def test_other_team_response_is_hidden(self):
        await self.CannedResponse.create(shortcut="reboot", body="<p>Try rebooting.</p>", team=self.other_team.id)
        self.assertNotIn("reboot", await self._shortcuts())
