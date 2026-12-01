# SPDX-License-Identifier: Apache-2.0
"""Canned responses: shortcut normalization, scoping, and personal-beats-shared resolution.

The lookup rules are the whole feature — an agent types a shortcut and must get *their*
wording, falling back to the shared one. The uniqueness half is guarded in two places
(`_unique_together` for personal entries, an explicit check for shared ones, which Postgres
can't constrain because NULLs compare distinct), so both paths are exercised here.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, ValidationError


class TestCannedResponse(TestCase):
    async def setUp(self):
        self.CannedResponse = get_model("CannedResponse")
        # The test DB seeds no user, and every lookup here is "what may *this* user insert" —
        # so the acting user has to be real, not the None the harness starts with.
        self.user = await self.ensure_admin_user()
        self.act_as(self.user)

    async def test_shortcut_is_normalized(self):
        """`/Refund `, `Refund` and `refund` are the same shortcut — stored one canonical way."""
        # A shortcut no shipped data uses: Helpdesk's demo ships a shared /refund.
        response = await self.CannedResponse.create(shortcut="/Restock-Fee ", body="<p>Fee.</p>")
        self.assertEqual(response[0].shortcut, "restock-fee")

    async def test_shortcut_with_spaces_is_rejected(self):
        with self.assertRaises(ValidationError):
            await self.CannedResponse.create(shortcut="out of office", body="<p>Away.</p>")

    async def test_duplicate_shared_shortcut_is_rejected(self):
        """The case the DB constraint cannot see: two owner-less responses, same shortcut."""
        await self.CannedResponse.create(shortcut="greeting", body="<p>Hello.</p>")
        with self.assertRaises(ValidationError):
            await self.CannedResponse.create(shortcut="greeting", body="<p>Hi there.</p>")

    async def test_personal_may_shadow_a_shared_shortcut(self):
        """An agent can claim a shared shortcut for their own wording without renaming it."""
        await self.CannedResponse.create(shortcut="thanks", body="<p>Shared wording.</p>")
        await self.CannedResponse.create(shortcut="thanks", body="<p>My wording.</p>", owner=self.user.id)

        resolved = await self.CannedResponse.resolve("thanks")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.owner_id, self.user.id, "personal response must win over the shared one")

    async def test_shared_resolves_when_no_personal_exists(self):
        await self.CannedResponse.create(shortcut="policy", body="<p>Our policy is…</p>")
        resolved = await self.CannedResponse.resolve("policy")
        self.assertIsNotNone(resolved)
        self.assertIsNone(resolved.owner_id)

    async def test_another_users_personal_response_is_not_offered(self):
        other = await get_model("User").create(name="Other Agent", email="other-agent@example.com")
        await self.CannedResponse.create(shortcut="private", body="<p>Theirs.</p>", owner=other[0].id)

        shortcuts = [r["shortcut"] for r in await self.CannedResponse.composer_options()]
        self.assertNotIn("private", shortcuts)

    async def test_composer_options_returns_insertable_bodies(self):
        await self.CannedResponse.create(shortcut="ack", body="<p>We're on it.</p>")
        options = [r for r in await self.CannedResponse.composer_options() if r["shortcut"] == "ack"]
        self.assertEqual(len(options), 1)
        self.assertIn("We're on it.", options[0]["body"])
