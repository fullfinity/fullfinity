# SPDX-License-Identifier: Apache-2.0
"""Setup's Default Language is the language a new user starts in.

The setting was on the Setup screen and nothing read it: every new user started without a
language (so in English) whatever it said. Blank still means that — and the form says so.

Run: ./fullfinity-server -c config.yaml test --module core -k test_default_language_setting
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestDefaultLanguageSetting(TestCase):
    async def _new_user(self, **vals):
        email = f"lang-{uuid.uuid4().hex[:8]}@example.com"
        return (await get_model("User").create(name="Lang Person", email=email, **vals))[0]

    async def _set_default(self, language):
        config = await get_model("Configuration").new({"default_language": language.id if language else None})
        await config.action_save()

    async def test_a_new_user_starts_in_the_default_language(self):
        german = await get_model("Language").filter(code="de").include_archived().first()
        if german is None:
            self.skipTest("German is not seeded")
        await german.update(active=True)
        await self._set_default(german)

        user = await self._new_user()
        self.assertEqual(user.language_id, german.id)

    async def test_an_explicit_language_wins(self):
        german = await get_model("Language").filter(code="de").include_archived().first()
        english = await get_model("Language").filter(code="en").first()
        if german is None or english is None:
            self.skipTest("languages are not seeded")
        await german.update(active=True)
        await self._set_default(german)

        user = await self._new_user(language=english.id)
        self.assertEqual(user.language_id, english.id)

    async def test_blank_leaves_the_user_on_the_source_language(self):
        await self._set_default(None)
        user = await self._new_user()
        self.assertIsNone(user.language_id)
