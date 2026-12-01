# SPDX-License-Identifier: Apache-2.0
"""Fixture for this module's `complex` ledger hook (schema_changes.yaml): the old
per-provider "create a link" switch on a meeting is carried onto its Video Call switch
before the column is dropped.

Run with:
    ./fullfinity-server -c config.yaml test --module integration_microsoft365 -k schema_replay
"""

from datetime import datetime, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.modules.integration_microsoft365.migrations import carry_teams_link_to_video_call


class CarrySwitchToVideoCallTest(TestCase):

    async def _meeting(self, name):
        start = datetime(2030, 5, 6, 9, 0)
        return (await get_model("Meeting").create(
            name=name, start_time=start, end_time=start + timedelta(hours=1), send_invitations=False,
        ))[0]

    async def test_switch_on_becomes_a_video_call(self):
        on = await self._meeting("Was on")
        off = await self._meeting("Was off")
        await self.execute_ddl("ALTER TABLE meeting ADD COLUMN IF NOT EXISTS teams_meeting_link boolean")
        try:
            await self.env.conn.execute("UPDATE meeting SET teams_meeting_link = TRUE WHERE id = $1", on.id)
            await self.env.conn.execute("UPDATE meeting SET teams_meeting_link = FALSE WHERE id = $1", off.id)

            await carry_teams_link_to_video_call(self.env)

            Meeting = get_model("Meeting")
            self.assertTrue((await Meeting.filter(id=on.id).bypass_cache().first()).video_call)
            self.assertFalse((await Meeting.filter(id=off.id).bypass_cache().first()).video_call)
        finally:
            await self.execute_ddl("ALTER TABLE meeting DROP COLUMN IF EXISTS teams_meeting_link")

    async def test_no_op_without_the_old_column(self):
        meeting = await self._meeting("Fresh")
        await carry_teams_link_to_video_call(self.env)
        self.assertFalse((await get_model("Meeting").filter(id=meeting.id).bypass_cache().first()).video_call)
