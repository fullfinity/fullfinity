# SPDX-License-Identifier: Apache-2.0
"""Fixture for the helpdesk_livechat data migrations (schema_changes.yaml).

Run with:
    ./fullfinity-server -c config.yaml test --module helpdesk_livechat -k replay
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx

from fullfinity.modules.helpdesk_livechat.migrations import (
    release_seeded_accent_to_follow_the_website_theme,
)


class TestSeededAccentReleaseReplay(TestCase):
    """A widget stored the old way — the near-black default — must come out blank, so it
    follows the installed website theme. A colour somebody chose must survive untouched."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Team = get_model("HelpdeskTeam")
        cls.team = await Team.filter(name="Support").first()
        if not cls.team:
            cls.team = (await Team.create(name="Support"))[0]

    async def _widget(self, color):
        widget = (await get_model("LiveChatChannel").create(
            name=f"Replay-{uuid.uuid4().hex[:6]}", team=self.team
        ))[0]
        env = env_ctx.get()
        # Raw SQL: the field no longer carries a default, but a stored accent is exactly what
        # an un-migrated database holds.
        await env.conn.execute(
            "UPDATE livechatchannel SET color = $1 WHERE id = $2", color, widget.id
        )
        return env, widget.id

    async def _color(self, env, widget_id):
        # Straight from the database: the migration writes SQL, so the ORM's cached instance
        # would still answer with the pre-migration value.
        return await env.conn.fetchval(
            "SELECT color FROM livechatchannel WHERE id = $1", widget_id
        )

    async def test_the_old_default_is_released(self):
        env, widget_id = await self._widget("#1a1a1a")

        await release_seeded_accent_to_follow_the_website_theme(env)

        self.assertIsNone(await self._color(env, widget_id))

    async def test_replay_is_idempotent_and_leaves_a_chosen_colour_alone(self):
        env, chosen_id = await self._widget("#2563eb")
        _env, released_id = await self._widget("#1a1a1a")

        await release_seeded_accent_to_follow_the_website_theme(env)
        await release_seeded_accent_to_follow_the_website_theme(env)

        self.assertEqual(await self._color(env, chosen_id), "#2563eb")
        self.assertIsNone(await self._color(env, released_id))
