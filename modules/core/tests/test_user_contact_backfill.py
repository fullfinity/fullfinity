# SPDX-License-Identifier: Apache-2.0
"""Every User gets a linked Contact — including the System user.

Fixture for schema-change id 12 (data: backfill_user_contacts).
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx


class TestUserContactBackfill(TestCase):
    async def test_system_user_has_a_contact(self):
        """The bootstrap now links a Contact to the System user (id 1)."""
        system = await get_model("User").filter(id=1).include_archived().first()
        self.assertIsNotNone(system)
        self.assertIsNotNone(system.contact_id)

    async def test_backfill_gives_a_contactless_user_a_contact(self):
        User = get_model("User")
        # Create a user (auto-gets a contact), then strip it to simulate a legacy
        # contactless row from before User.create() auto-created contacts.
        user = (await User.create([{
            "name": "Legacy User", "email": "legacy@example.com", "identifier": "legacy_user",
        }]))[0]
        await user.update(contact=None)
        user = await User.filter(id=user.id).first()
        self.assertIsNone(user.contact_id)

        from fullfinity.modules.core.migrations import backfill_user_contacts
        await backfill_user_contacts(env_ctx.get())

        user = await User.filter(id=user.id).first()
        self.assertIsNotNone(user.contact_id)
        await user.fetch_related("contact")
        self.assertEqual(user.contact.name, "Legacy User")

    async def test_backfill_is_idempotent(self):
        from fullfinity.modules.core.migrations import backfill_user_contacts
        # A second pass with everyone already linked creates nothing new.
        before = await get_model("Contact").filter().count()
        await backfill_user_contacts(env_ctx.get())
        after = await get_model("Contact").filter().count()
        self.assertEqual(before, after)
