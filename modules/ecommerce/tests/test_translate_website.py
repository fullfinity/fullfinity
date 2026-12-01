# SPDX-License-Identifier: Apache-2.0
"""The website's Translate button, pressed by the people who run the website.

Three things refused it, found by the role crawl: a website admin was refused reading the
shop's categories while it collected the text to translate; a site with no AI provider
configured answered every press with a traceback; and a run that DID translate raised on a
name it never defined when it reported what it had done.
"""
from unittest import mock

from fullfinity.engine.base import AccessError, UserError, get_model
from fullfinity.engine.testing import TestCase


async def _fake_ai(strings, code, name):
    return {source: f"[{code}] {source}" for source in strings}


class TestTranslateWebsite(TestCase):
    async def setUp(self):
        self.website = await get_model("Website").filter().first()
        if not self.website:
            self.skipTest("no website fixture")
        await self.website.update(shop_enabled=True)
        Language = get_model("Language")
        if not await Language.filter(code="zz").first():
            await Language.create(name="Testish", code="zz", active=True)
        await get_model("EcommerceCategory").create(
            name="Single-Origin Beans", published=True, website=self.website.id,
        )

    async def test_a_website_admin_translates_the_whole_site(self):
        with mock.patch("fullfinity.engine.translation.translate_strings_with_ai", _fake_ai):
            async with self.act_as_role("website_admin"):
                result = await self.website.action_translate_all_pages()

        self.assertEqual(result["type"], "notify")
        made = await get_model("Translation").filter(
            source="Single-Origin Beans", language__code="zz"
        ).first()
        self.assertIsNotNone(made, "the shop's category was not collected")
        self.assertEqual(made.value, "[zz] Single-Origin Beans")

    async def test_no_ai_provider_is_a_message_not_a_traceback(self):
        with mock.patch("fullfinity.engine.translation.get_config", return_value=None):
            async with self.act_as_role("website_admin"):
                with self.assertRaises(UserError):
                    await self.website.action_translate_all_pages()

    async def test_a_read_only_website_user_cannot_rewrite_the_translations(self):
        """The catalogue write is elevated, so the caller's right to change the site is
        checked first — the button is hidden from a website user, the API must refuse too."""
        with mock.patch("fullfinity.engine.translation.translate_strings_with_ai", _fake_ai):
            async with self.act_as_role("website_user"):
                with self.assertRaises(AccessError):
                    await self.website.action_translate_all_pages()
        self.assertIsNone(await get_model("Translation").filter(
            source="Single-Origin Beans", language__code="zz"
        ).first())
